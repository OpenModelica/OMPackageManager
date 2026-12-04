import collections
import fnmatch
import glob
import json
import OMPython
import os
import pygit2
import re
import requests
import shutil
import time
import zipfile
from github import Github, Auth
from atlassian import Bitbucket

from ompackagemanager import common

# Declaring namedtuple()
Branch = collections.namedtuple('Branch', ['name', 'sha'])
Tag = collections.namedtuple('Tag', ['name', 'sha'])


bitbucket = Bitbucket(url="https://api.bitbucket.org")


def removerepo(ghurl: str, repopath: str) -> None:
    print("Removing repository " + ghurl)
    shutil.rmtree(repopath)


tagregex = re.compile('^refs/tags')


def alltags(gitrepo: pygit2.Repository) -> list[Tag]:
    return list(Tag(remove_prefix(e, "refs/tags/"), str(gitrepo.lookup_reference_dwim(e).target))
                for e in filter(lambda r: tagregex.match(r), gitrepo.listall_references()))


def remove_prefix(text: str, prefix: str) -> str:
    """Remove `prefix` from `text`."""
    return text[text.startswith(prefix) and len(prefix):]


def allbranches(gitrepo: pygit2.Repository) -> list[Branch]:
    return [Branch(remove_prefix(e, "origin/"), str(gitrepo.lookup_reference_dwim(e).target))
            for e in gitrepo.branches.remote]


GIT_ATTEMPTS = 3
GIT_RETRY_DELAY = 30  # seconds, doubled after each failed attempt
unfetchedRepos = []  # the (url, error) of each repository whose cached clone or stored libraries were used instead
failedLoads = []  # the (path, tagName, error) of each library file omc did not load
PROBLEMS_FILE = "updateinfo-problems.txt"


def with_retries(action, what: str):
    """Runs action(), retrying when the server fails (a 504 gateway timeout, a dropped connection)"""
    delay = GIT_RETRY_DELAY
    for attempt in range(1, GIT_ATTEMPTS + 1):
        try:
            return action()
        except pygit2.GitError as e:
            if attempt == GIT_ATTEMPTS:
                raise pygit2.GitError("%s failed after %d attempts: %s" % (what, GIT_ATTEMPTS, e)) from e
            print("%s failed (attempt %d of %d): %s; retrying in %d s" % (what, attempt, GIT_ATTEMPTS, e, delay))
            time.sleep(delay)
            delay *= 2


fetchrefspecs = ["+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*"]


def getgitrepo(url: str, repopath: str, sha: str = None) -> pygit2.Repository:
    """The clone of url in repopath, fetched; when the server does not answer, the cached clone if it has sha"""
    if os.path.exists(repopath):
        gitrepo = pygit2.Repository(repopath)
        if len(gitrepo.remotes) != 1 or gitrepo.remotes[0].url != url:
            removerepo(url, repopath)
        else:
            try:
                # Fetch the tags explicitly: by default libgit2 only follows tags that point into fetched branches,
                # so a tag on a commit no branch contains (a release tagged off a side branch) would never arrive
                with_retries(lambda: gitrepo.remotes[0].fetch(fetchrefspecs),
                             "Fetching %s into %s" % (url, repopath))
            except pygit2.GitError as e:
                # One unreachable server must not stop the whole index update: keep what was fetched last time
                if sha is not None and gitrepo.get(sha) is None:
                    raise pygit2.GitError("%s; the cached clone does not have %s" % (e, sha)) from e
                print("WARNING: %s; using the cached clone" % e)
                unfetchedRepos.append((url, str(e)))
    if not os.path.exists(repopath):
        def clone():
            if os.path.exists(repopath):  # left half done by a failed attempt
                shutil.rmtree(repopath)
            return pygit2.clone_repository(url, repopath)
        with_retries(clone, "Cloning %s into %s" % (url, repopath))
    gitrepo = pygit2.Repository(repopath)
    return gitrepo


def insensitive_glob(pattern: str) -> list[str]:
    def either(c: str) -> str:
        return '[%s%s]' % (c.lower(), c.upper()) if c.isalpha() else c
    return glob.glob(''.join(either(char) for char in pattern))


def find_library_files(repopath: str, libname: str, extraPaths: list[str] | None) -> list[str]:
    """Find the files that could hold library `libname` in the repository root and in `extraPaths`."""

    hits = []
    for extraPath in ([""] + (extraPaths or [])):
        p = os.path.join(repopath, extraPath) if extraPath != "" else repopath
        hits += (
            insensitive_glob(os.path.join(p, libname, "package.mo")) +
            insensitive_glob(os.path.join(p, libname + " *", "package.mo")) +
            insensitive_glob(os.path.join(p, libname + "-*", "package.mo")) +
            insensitive_glob(os.path.join(p, libname + ".mo")) +
            insensitive_glob(os.path.join(p, libname + " *.mo")) +
            insensitive_glob(os.path.join(p, libname + "-*.mo")) +
            insensitive_glob(os.path.join(p, libname + "*", libname + ".mo")) +
            insensitive_glob(os.path.join(p, libname + "*", libname + "-*.mo")) +
            insensitive_glob(os.path.join(p, libname + "*", libname + " *.mo")))
    return hits


def duplicate_library_warning(key: str, libname: str, tagName: str, hits: list[str], repopath: str) -> str:
    """Banner for a library from `names` that was found more than once, which makes the updater skip it."""

    rule = "!" * 100
    lines = [rule,
             "!!! WARNING: library %s of repos.json entry %s is found %d times in %s:" % (
                 libname, key, len(hits), tagName)]
    lines += ["!!!   " + os.path.relpath(hit, repopath) for hit in sorted(hits)]
    lines += ["!!! %s is SKIPPED and will not be in the index for %s." % (libname, tagName),
              "!!! Remove the extra copies from the repository or adjust search-extra-paths in repos.json.",
              rule]
    return "\n".join(lines)


def collect_release_zips(repo, pattern: str) -> dict[str, str]:
    """Map git tag name to the release asset to use instead of the git tree."""

    zipurls: dict[str, str] = {}
    for release in repo.get_releases():
        if release.draft:
            continue
        assets = [asset for asset in release.assets if fnmatch.fnmatch(asset.name, pattern)]
        if not assets:
            continue
        if len(assets) > 1:
            raise Exception(
                "Release %s of %s has several assets matching %s: %s. "
                "Set \"github-releases\" to a pattern that matches only one of them." %
                (release.tag_name, repo.full_name, pattern, sorted(asset.name for asset in assets)))
        zipurls[release.tag_name] = assets[0].browser_download_url
    return zipurls


def collect_branches_tags(entry: dict, key: str, repopath: str,
                          github_api: Github) -> tuple[list[Branch], list[Tag], str, dict[str, str]]:
    """Collect branches, tags, git URL and release zip-files for repos.json `entry`."""

    branches: list[Branch] = []
    tags: list[Tag] = []
    giturl = ""
    zipurls: dict[str, str] = {}

    if "github" in entry:
        try:
            repo = github_api.get_repo(entry["github"])
            branches = list(Branch(b.name, b.commit.sha) for b in repo.get_branches())
            tags = list(Tag(b.name, b.commit.sha) for b in repo.get_tags())
            giturl = "https://github.com/%s.git" % entry["github"]
            releases = entry.get("github-releases")
            if releases:
                zipurls = collect_release_zips(repo, releases if isinstance(releases, str) else "*.zip")
            if entry.get("github-releases-only"):
                if not releases:
                    raise Exception("\"github-releases-only\" needs \"github-releases\"")
                tags = [tag for tag in tags if tag.name in zipurls]
        except BaseException:
            print("Failed to get github entry: %s" % entry["github"])
            raise
    elif "git" in entry:
        giturl = entry["git"]
        gitrepo = getgitrepo(giturl, repopath + ".git")
        branches = allbranches(gitrepo)
        bitbucket_api_download = entry.get("bitbucket-api-downloads-instead-of-tags")
        if bitbucket_api_download:
            tags = []
            for download in bitbucket._get_paged("2.0/repositories/%s/downloads" % bitbucket_api_download):
                name = download["name"]
                if name.endswith(".zip") and name.startswith(key):
                    ver = common.VersionNumber(name[len(key):-4].strip("-").strip(" "))
                    if ver.major == 0 and ver.minor == 0 and ver.patch == 0:
                        continue
                    tags.append(Tag("v" + str(ver), ""))
                    zipurls["v" + str(ver)] = download["links"]["self"]["href"]
        else:
            tags = alltags(gitrepo)
    elif "zipfiles" in entry:
        branches = []
        tags = [Tag(name, "") for name in entry["zipfiles"]]
        zipurls = dict(entry["zipfiles"])
        giturl = ""

    return branches, tags, giturl, zipurls


def normalize_version(version: str, tagName: str, entry: dict) -> str:
    """Use tag name to normalize version string"""

    if version == "":
        version = str(common.VersionNumber(tagName))
    else:
        v1 = common.VersionNumber(version)
        v2 = common.VersionNumber(tagName)

        tagOverride = entry.get("semverTagOverridesAnnotation", False)
        if len(v2.prerelease) == 0 and tagOverride and (v2 > v1 or tagOverride == "alsoNewerVersions"):
            v1 = v2

        prereleaseOverride = entry.get("semverPrereleaseOverridesAnnotation")
        if len(v2.prerelease) > 0 and (len(v1.prerelease) == 0 or prereleaseOverride):
            v1.prerelease = v2.prerelease
            if tagName in ["master", "main", "trunk"] and len(v2.build) == 0:
                v1.build = []

        if v1.major == v2.major and v1.minor == v2.minor and v1.patch == v2.patch and len(
                v1.prerelease) == 0 and len(v1.build) == 0:
            version = str(v2)
        else:
            version = str(v1)

    # Remove useless prefixes
    if version.startswith("0.0.0-"):
        version = version[6:]
    if version.startswith("+"):
        version = version[1:]

    return version


def load_library(libname: str, tagName: str, path: str, omc: OMPython.OMCSessionZMQ) -> bool:
    """Load the Modelica file of a library into omc.

    OMPython raises OMCSessionException for every error omc reports, so a library
    that does not load (e.g. a package.order or class name mismatch) has to be caught
    here and skipped, it must not stop the update of the whole index.

    Args:
        libname (str): Library name
        tagName (str): Name of Git tag
        path (str): Modelica file of the library
        omc (OMPython.OMCSessionZMQ): OMC session

    Returns:
        bool: True if the library was loaded.
    """

    try:
        if not omc.sendExpression("loadFile(\"%s\", uses=false)" % path):
            print("Failed to load file %s in %s" % (path, tagName))
            failedLoads.append((path, tagName, "loadFile returned false"))
            return False
        classNamesAfterLoad = omc.sendExpression("getClassNames()")
    except OMPython.OMCSessionException as e:
        print("Failed to load file %s in %s: %s" % (path, tagName, e))
        failedLoads.append((path, tagName, str(e)))
        return False
    if libname not in classNamesAfterLoad:
        print("Did not load the library? ")
        print(classNamesAfterLoad)
        failedLoads.append((path, tagName, "%s is not among the loaded classes %s" % (libname, classNamesAfterLoad)))
        return False
    return True


def new_libentry(libname: str,
                 tagName: str,
                 entry,
                 hits: list[str],
                 repopath: str,
                 omc: OMPython.OMCSessionZMQ) -> dict[str, str]:
    """Create new entry for Modelica library.

    Args:
        libname (str): Library name
        tagName (str): Name of Git tag
        entry (_type_): Entry from repos.json
        hits (list[str]): Possible locations for Modelica file
        repopath (str): Path to git repository
        omc (OMPython.OMCSessionZMQ): OMC session

    Returns:
        dict[str, str]: `libentry` with keys `version`, `path`, `uses`, `provides` and `convertFromVersion`.
    """

    version = omc.sendExpression("getVersion(%s)" % libname)
    if not isinstance(version, str):
        version = ""
    version = normalize_version(version, tagName, entry)

    uses = omc.sendExpression("getUses(%s)" % libname)
    if uses is None:
        uses = []
    uses = sorted([[e[0], str(common.VersionNumber(e[1]))] for e in uses])
    for ignore in entry.get("ignore-uses", []):
        uses = [use for use in uses if use[0] != ignore]

    # Get conversions
    conversions = omc.sendExpression("getConversionsFromVersions(%s)" % libname)
    if conversions is None:
        withoutConversion, withConversion = [], []
    else:
        withoutConversion, withConversion = conversions
    withoutConversion = list(filter(None, [str(ver)
                             for ver in sorted([common.VersionNumber(v) for v in withoutConversion])]))
    withConversion = list(filter(None, [str(ver) for ver in sorted([common.VersionNumber(v) for v in withConversion])]))
    path = hits[0][len(repopath) + 1:]
    if os.path.basename(hits[0]) == "package.mo":
        path = os.path.dirname(path)

    libentry = {"version": version, "path": path}
    if len(uses) > 0:
        libentry["uses"] = dict(uses)
    if len(withoutConversion) > 0:
        libentry["provides"] = withoutConversion
    if len(withConversion) > 0:
        libentry["convertFromVersion"] = withConversion

    return libentry


def prune_removed_repos(serverdata: dict, repos: dict) -> list:
    """Remove the stored data of the repositories that are no longer in repos.json; returns their keys."""
    removed = sorted(key for key in serverdata if key not in repos)
    for key in removed:
        print("Removing the stored data for %s, it is no longer in repos.json" % key)
        del serverdata[key]
    return removed


def collect_or_keep_stored(entry: dict, key: str, repopath: str, github_api: Github,
                           serverdata: dict) -> tuple[list[Branch], list[Tag], str, dict[str, str]] | None:
    """collect_branches_tags, or None when the git server of `key` cannot be reached and there is no cached clone,
    but rawdata.json has its libraries: they then stay as of the previous run.

    A server that does not answer, or blocks the runner (gitlab.liu.se answers GitHub Actions with a browser
    check page), must not stop the update of all other libraries."""

    try:
        return collect_branches_tags(entry, key, repopath, github_api)
    except pygit2.GitError as e:
        if "git" not in entry or not serverdata.get(key, {}).get("refs"):
            raise
        print("WARNING: %s; keeping the libraries of %s from rawdata.json" % (e, key))
        unfetchedRepos.append((entry["git"], str(e)))
        return None


def main():
    """Generate up-to-date `rawdata.json` from `repos.json`.

    Queries the repositories where the libraries are stored.
    """

    token = Auth.Token(os.environ["GITHUB_AUTH"])
    github_api = Github(auth=token)

    omc = OMPython.OMCSessionZMQ()

    with open("repos.json", "r") as f:
        data = json.load(f)
    if os.path.exists("rawdata.json"):
        serverdata = json.load(open("rawdata.json"))
    else:
        serverdata = {}

    if not os.path.exists("cache"):
        os.mkdir("cache")

    duplicateWarnings = []
    brokenRefs = []

    namesInFile = set()
    for key in data.keys():
        for name in data[key].get("names", []):
            if name in namesInFile:
                raise Exception(key + " exists multiple times")
            namesInFile.add(name)

    for key in sorted(data.keys()):
        entry = data[key]
        repopath = os.path.join("cache", key)
        if "ignore" in entry:
            continue

        if len(insensitive_glob(repopath)) > 1:
            for d in insensitive_glob(repopath):
                print("Cleaning duplicate case-insensitive names")
                shutil.rmtree(d)

        if "github" in entry or "git" in entry or "zipfiles" in entry:
            collected = collect_or_keep_stored(entry, key, repopath, github_api, serverdata)
            if collected is None:
                continue
            branches, tags, giturl, zipurls = collected

            if key not in serverdata:
                serverdata[key] = {}
                print("Did not have stored data for " + key)
            if "refs" not in serverdata[key]:
                serverdata[key]["refs"] = {}
            ignoreTags = set()
            if "ignore-tags" in entry:
                ignoreTags = set(entry["ignore-tags"])
            objects = []
            for (name, sha) in branches:
                if name in (entry.get("branches") or []):
                    objects.append((entry["branches"][name], sha, None))
            for (name, sha) in tags:
                if name not in ignoreTags:
                    objects.append((name, sha, zipurls.get(name)))

            if not objects:
                raise Exception("No commits or zip-files found for %s" % key)

            tagsDict = serverdata[key]["refs"]
            refNames = set()

            for (tagName, sha, zipurl) in objects:
                if not isinstance(tagName, str):
                    names = tagName["names"]
                    tagName = tagName["version"]
                else:
                    names = entry["names"]
                refNames.add(tagName)
                v = common.VersionNumber(tagName)
                # v3.2.1+build.0-beta.1 is not a pre-release...
                for build in v.build:
                    if "-" in build:
                        raise Exception("Release build string looks like a pre-release: %s" % v)
                if tagName not in tagsDict:
                    tagsDict[tagName] = {}
                thisTagBackup = tagsDict[tagName]
                thisTag = tagsDict[tagName]

                refkeys = {"sha": sha} if sha else {}
                if zipurl:
                    refkeys["zip"] = zipurl
                if any(thisTag.get(k) != val for (k, val) in refkeys.items()):
                    if zipurl:
                        try:
                            os.unlink(repopath)
                        except BaseException:
                            pass
                        try:
                            shutil.rmtree(repopath)
                        except FileNotFoundError:
                            pass
                        os.mkdir(repopath)
                        try:
                            zipfilepath = repopath + "-" + tagName + ".zip"
                            with open(zipfilepath, 'wb') as fout:
                                fout.write(requests.get(zipurl, allow_redirects=True).content)
                            with zipfile.ZipFile(zipfilepath, 'r') as zip_ref:
                                zip_ref.extractall(repopath)
                        except zipfile.BadZipfile:
                            print(
                                "Failed to download or extract zip file from URL: %s downloaded to %s" %
                                (zipurl, zipfilepath))
                            raise
                    else:
                        gitrepo = getgitrepo(giturl, repopath + ".git", sha)
                        try:
                            gitrepo.checkout_tree(
                                gitrepo.get(sha),
                                strategy=pygit2.GIT_CHECKOUT_FORCE | pygit2.GIT_CHECKOUT_RECREATE_MISSING)
                            try:
                                os.unlink(repopath)
                            except BaseException:
                                pass
                            try:
                                shutil.rmtree(repopath)
                            except FileNotFoundError:
                                pass
                            shutil.copytree(repopath + ".git", repopath)
                        except BaseException:
                            print("Failed to checkout %s from repo: %s with SHA %s" % (tagName, repopath, sha))
                            print("Usually this error happens if somebody force-pushed to a repository.")
                            print("We will delete our own cache of %s now!" % repopath)
                            print("PLEASE RERUN THIS SCRIPT!")
                            # Remove the clone too, not only the checkout: the rerun has to clone afresh
                            for path in (repopath, repopath + ".git"):
                                try:
                                    os.unlink(path)
                                except BaseException:
                                    pass
                                try:
                                    shutil.rmtree(path)
                                except FileNotFoundError:
                                    pass
                            raise
                    omc.sendExpression("OpenModelica.Scripting.getErrorString()")

                    provided = {}
                    for libname in names:
                        hits = insensitive_glob(
                            os.path.join(repopath, "package.mo"))
                        if len(hits) == 1:
                            if libname != entry["names"][0]:
                                continue
                        else:
                            hits = find_library_files(repopath, libname, entry.get("search-extra-paths"))
                        if len(hits) > 1:
                            warning = duplicate_library_warning(key, libname, tagName, hits, repopath)
                            print(warning)
                            duplicateWarnings.append(warning)
                            continue
                        if len(hits) != 1:
                            print(str(len(hits)) + " hits for " + libname + " in " + tagName + ": " + str(hits))
                            print(
                                "Check that " +
                                libname +
                                "/package.mo exists in tag: " +
                                tagName +
                                ". Maybe wrong spelling? If different naming than the repo add it to the 'names' for the lib in repos.json")
                            continue
                        omc.sendExpression("clear()")
                        if "standard" in entry:
                            grammar = common.findMatchingLevel(tagName, entry["standard"])
                            if grammar is None:
                                grammar = "latest"
                        else:
                            grammar = "latest"
                        omc.sendExpression("setCommandLineOptions(\"--std=%s\")" % grammar)

                        if not load_library(libname, tagName, hits[0], omc):
                            continue

                        libentry = new_libentry(libname, tagName, entry, hits, repopath, omc)
                        provided[libname] = libentry
                    try:
                        errorString = omc.sendExpression("OpenModelica.Scripting.getErrorString()")
                    except UnicodeDecodeError:
                        print("UnicodeDecodeError for %s %s" % (key, tagName))
                        raise
                    if len(provided) == 0:
                        # + ":" + errorString)
                        print("Broken for " + key + " " + tagName)
                        tagsDict[tagName] = thisTagBackup
                        if "libs" not in thisTagBackup:
                            del tagsDict[tagName]
                            refNames.discard(tagName)
                            brokenRefs.append("%s %s: no library loaded, it is not in the index" % (key, tagName))
                        else:
                            brokenRefs.append("%s %s: no library loaded, the index keeps the previous entry" %
                                              (key, tagName))
                        continue
                    thisTag["libs"] = provided
                    thisTag.update(refkeys)
                    for stale in {"sha", "zip"} - refkeys.keys():
                        thisTag.pop(stale, None)
                    if "broken" in thisTag:
                        del thisTag["broken"]
                # level = getSupportLevel(tagName, entry["support"])
                # thisTag["support"] = level
            for stale in sorted(set(tagsDict) - refNames):
                print("Removing %s %s; it is no longer listed by repos.json" % (key, stale))
                del tagsDict[stale]
            serverdata[key]["refs"] = tagsDict
        else:
            raise Exception("Don't know how to handle entry for %s: %s" % (key, entry))
    prune_removed_repos(serverdata, data)
    with open("rawdata.json", "w") as io:
        json.dump(serverdata, io, sort_keys=True, indent=2)

    if unfetchedRepos:
        print("\n%d repositories could not be fetched, their libraries are as of the previous run:" %
              len(unfetchedRepos))
        for url, error in unfetchedRepos:
            print("  %s\n    %s" % (url, error))
    if duplicateWarnings:
        print("\n%d libraries were skipped because they are found more than once:" % len(duplicateWarnings))
        for warning in duplicateWarnings:
            print(warning)

    problems = brokenRefs
    problems += ["%s in %s did not load: %s" % (path, tagName, error) for (path, tagName, error) in failedLoads]
    problems += ["%s could not be fetched, its libraries are as of the previous run: %s" % (url, error)
                 for (url, error) in unfetchedRepos]
    problems += [warning.strip() for warning in duplicateWarnings]
    common.write_problems(PROBLEMS_FILE, "updateinfo skipped these libraries:", problems)
