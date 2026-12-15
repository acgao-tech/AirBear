#!/usr/bin/env python3
#
# Builds the AirBear receiver package, dist/airbear-receiver_<version>_<arch>.deb, from root/ (the files as
# installed), debian/ (the changelog and maintainer scripts) and the decoders built by decoder/build-readsb.sh,
# decoder/build-aiscatcher.sh, decoder/build-dump978.sh, decoder/build-autorx.sh, decoder/build-acarsdec.sh,
# decoder/build-dumpvdl2.sh and decoder/build-dsd-neo.sh (decoder/out/<arch>/; acarsdec and dumpvdl2 link
# decoder/build-libacars.sh's library in, and dsd-neo decoder/build-mbelib-neo.sh's), for each architecture all seven
# have been built for. decoder/build-pan.sh builds airbear-pan from pan/airbear-pan.c the same way, and the package
# installs it beside airbear-spectrum. A service is not packaged without the program it executes: airbear-spectrum
# with no airbear-pan is a service that cannot open a dongle.
#
#   ./build.py [--allow-unreleased]
#
# Needs only Python 3: the .deb is an ar archive of debian-binary, control.tar.xz and data.tar.xz, written here
# directly so it builds the same on a Mac as on the Pi. Timestamps come from the changelog, so the same source
# always makes the same package.
#
# The package's version is debian/changelog's top entry, so it builds only what that entry released: it stops, before
# anything is written, while root/, debian/ (but the changelog), build.py or the decoder builds in decoder/out/<arch>/
# have changed since the commit that last changed debian/changelog, committed or not, unless the changelog's top entry
# is a new one, not yet committed (the release being built). A package with changes its version doesn't have, put
# where install.sh downloads it, reaches no receiver that has that version already (apt says it's the newest and
# installs nothing): 1.10.0's was built before the last change to its voice port, and a QA cycle's fixes followed it.
# --allow-unreleased builds anyway, for a package that won't be published (to try on a Pi). Outside a git checkout, or
# without git, it can't tell, and says so as it builds.
#
# Each decoder's build script records the checksum of the build the package ships (<ARCH>_BINARY_SHA256), and only
# that build is packaged: a binary in decoder/out/<arch>/ that's been rebuilt, replaced or damaged since stops the
# build, before anything is written, until it's checked and its checksum recorded. The source the build script names
# is then the source of what's in the package.
#
# dist/ ends up with what to publish, and only that: each package, as airbear-receiver_<arch>.deb too (the name
# install.sh downloads), their checksums, install.sh, and the decoders' source, libacars', mbelib-neo's and the two
# sources dsd-neo fetches itself (PFFFT and TETRA_crypto) included, with the scripts that build them and AirBear's
# patches to dump978-fa, radiosonde_auto_rx and dsd-neo (the GPL, and the LGPL part of dump978-fa, require publishing
# it with the binaries, and the GPL counts the scripts that control the build as part of the source). A file left from
# an earlier version — an older package, or a decoder source this release no longer ships — is removed.
#
import argparse
import email.utils
import gzip
import hashlib
import io
import os
import re
import subprocess
import sys
import shutil
import tarfile
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "root")
DEBIAN = os.path.join(HERE, "debian")
DECODER = os.path.join(HERE, "decoder")
DIST = os.path.join(HERE, "dist")

PACKAGE = "airbear-receiver"
MAINTAINER = "ACGAO <admin@acgao.com>"

# Python 3.10 at least: the services' annotations (`float | None` and the like) are evaluated as each function is
# defined, which Python 3.9 can't do (airbear-dmr, airbear-admin, airbear-aprs and airbear-datalink stop with a
# TypeError as they start). Raspberry Pi OS 12, the oldest release the package supports, has 3.11, and no Debian or
# Ubuntu release with the libssl3 the package needs has a Python older than 3.10 (Ubuntu 22.04's is 3.10), so 3.9
# was never one it could be installed with.
CONTROL = """\
Package: {package}
Version: {version}
Architecture: {arch}
Maintainer: {maintainer}
Installed-Size: {installed_size}
Depends: python3 (>= 3.10), python3-dbus, python3-gi, bluez, rtl-sdr, librtlsdr0, libzstd1, zlib1g, libstdc++6, libsoapysdr0.8, soapysdr0.8-module-rtlsdr, direwolf, adduser, systemd, iproute2, iw, python3-numpy, python3-requests, python3-flask, python3-flask-socketio, python3-dateutil, python3-semver, sox, usbutils, libfftw3-single3, libglib2.0-0t64 | libglib2.0-0, libcjson1, libjansson4, libsndfile1, libssl3t64 | libssl3
Recommends: avahi-daemon
Section: hamradio
Priority: optional
Homepage: https://acgao.com/airbear-setup/
Description: AirBear receiver: ADS-B, APRS, AIS, ACARS, VDL2, UAT, radiosonde, DMR, Remote ID and GPS feeds for the AirBear app
 Turns a Raspberry Pi with RTL-SDR dongles into a receiver for the AirBear app.
 It decodes aircraft (ADS-B, 1090 MHz), APRS stations (144 MHz), ships (AIS,
 162 MHz), aircraft datalink messages (ACARS, 131 MHz, and VDL Mode 2, 136.975
 MHz), in the United States aircraft on 978 MHz (UAT), weather balloons
 (radiosondes, 400 to 406 MHz) and DMR radios and their calls' voice (441 MHz),
 hears drones (Remote ID, over Bluetooth and Wi-Fi), reads a USB GPS, and
 serves them on TCP ports 30047 (and 30003), 8001, 5010, 15550, 15555, 30979
 (and 30978), 4030, 4410 (and 4411 for the voice), 4420 (and 4421 for its audio), 3411 and 10110, on the
 network and over Bluetooth LE. It keeps a permanent record of what it hears
 and serves that to the app on port 30200, over both too. The app manages the
 receiver on port 30100, over both too, and readsb's raw and Beast output is
 on 30002 and 30005 for other ADS-B tools.
 "airbear status" shows how it's doing, and "sudo airbear setup" chooses which
 dongle does what.
"""

# The decoders the package ships, built from source kept in decoder/out/: the binary's name (in usr/lib/airbear;
# radiosonde_auto_rx is a directory of them, with its Python), the name of its source tarball, the script that builds
# it (which names the version and checksum), where its source comes from, and the placeholder for its version in root/.
DECODERS = [
    ("readsb", "readsb", "build-readsb.sh", "https://github.com/wiedehopf/readsb/archive/refs/tags/v{version}.tar.gz", "@READSB_VERSION@"),
    ("AIS-catcher", "AIS-catcher", "build-aiscatcher.sh", "https://github.com/jvde-github/AIS-catcher/archive/refs/tags/v{version}.tar.gz", "@AISCATCHER_VERSION@"),
    ("dump978-fa", "dump978-fa", "build-dump978.sh", "https://github.com/flightaware/dump978/archive/refs/tags/v{version}.tar.gz", "@DUMP978_VERSION@"),
    ("auto_rx", "radiosonde_auto_rx", "build-autorx.sh", "https://github.com/projecthorus/radiosonde_auto_rx/archive/refs/tags/v{version}.tar.gz", "@AUTORX_VERSION@"),
    ("acarsdec", "acarsdec", "build-acarsdec.sh", "https://github.com/f00b4r0/acarsdec/archive/refs/tags/v{version}.tar.gz", "@ACARSDEC_VERSION@"),
    ("dumpvdl2", "dumpvdl2", "build-dumpvdl2.sh", "https://github.com/szpajder/dumpvdl2/archive/refs/tags/v{version}.tar.gz", "@DUMPVDL2_VERSION@"),
    ("dsd-neo", "dsd-neo", "build-dsd-neo.sh", "https://github.com/arancormonk/dsd-neo/archive/refs/tags/v{version}.tar.gz", "@DSDNEO_VERSION@"),
]

# Programs this repository builds, which a service runs. Each is (the name installed in usr/lib/airbear, the build
# script in decoder/, the source published next to the package). The script records <ARCH>_BINARY_SHA256 of
# decoder/out/<arch>/<name>, and built_decoders packages that binary with the same check as a third-party decoder.
# librtlsdr, which airbear-pan links, is already in Depends (librtlsdr0); the binary is the dependency that was not.
PROGRAMS = [
    ("airbear-pan", "build-pan.sh", "pan/airbear-pan.c"),
]

# Libraries built from source kept in decoder/out/ and linked statically into the decoders above, so nothing of theirs
# is installed; their source is published with the decoders': the name of the source, the script, where the source
# comes from, the placeholder for its version in root/, and the tarball's name (mbelib-neo's release asset says
# "source").
LIBRARIES = [
    ("libacars", "build-libacars.sh", "https://github.com/szpajder/libacars/archive/refs/tags/v{version}.tar.gz", "@LIBACARS_VERSION@", "{source}-{version}.tar.gz"),
    ("mbelib-neo", "build-mbelib-neo.sh", "https://github.com/arancormonk/mbelib-neo/releases/download/v{version}/mbelib-neo-{version}-source.tar.gz", "@MBELIBNEO_VERSION@", "{source}-{version}-source.tar.gz"),
]

# Sources a decoder's build fetches itself, at revisions and checksums its build script keeps (<PREFIX>_REVISION and
# <PREFIX>_SHA256), kept in decoder/out/ and published with the rest: dsd-neo's PFFFT and TETRA_crypto. The name of
# the source, the script, the prefix, and where it comes from. The revision goes in root/ for @<PREFIX>_REVISION@.
EXTRA_SOURCES = [
    ("pffft", "build-dsd-neo.sh", "PFFFT", "https://codeload.github.com/arancormonk/pffft/tar.gz/{version}"),
    ("TETRA_crypto", "build-dsd-neo.sh", "TETRA_CRYPTO", "https://codeload.github.com/MidnightBlueLabs/TETRA_crypto/tar.gz/{version}"),
]

# AirBear's changes to a decoder's source, published with it (the GPL asks for them with the source).
PATCHES = ["dump978-std-regex.patch", "auto_rx-airbear.patch", "dsd-neo-static-mbelib.patch"]

# Licensing records in a source's tarball that the copyright file only sums up, installed as they are under
# usr/share/doc/airbear-receiver/<source>/: dsd-neo's COPYRIGHT and THIRD_PARTY.md, the full texts of the notices its
# code keeps (LICENSES/: gqrx-scanner's MIT licence, Simon Rockliff's notice, the BCH3 notice and the rest) and its
# licensing review (legal/), and mbelib-neo's notices and review. The source, and the files and folders (ending in /)
# to take from the top of its tarball; a release that no longer has one stops the build.
NOTICES = [
    ("dsd-neo", ["COPYRIGHT", "THIRD_PARTY.md", "LICENSES/", "legal/"]),
    ("mbelib-neo", ["LICENSES/", "legal/"]),
]

# Files installed executable; everything else is 0644.
EXECUTABLE = re.compile(r"^(usr/bin/[^/]+|usr/lib/airbear/airbear-[^/.]+)$")

MAINTAINER_SCRIPTS = ["postinst", "prerm", "postrm"]


def changelog_version_and_time():
    with open(os.path.join(DEBIAN, "changelog")) as f:
        text = f.read()
    version = re.match(r"^\S+ \(([^)]+)\)", text).group(1)
    date = re.search(r"^ -- .*?>  (.+)$", text, re.M).group(1)
    return text, version, int(email.utils.parsedate_to_datetime(date).timestamp())


def top_version(changelog):
    """The version of a changelog's top entry, or None if it has none."""
    match = re.match(r"^\S+ \(([^)]+)\)", changelog)
    return match.group(1) if match else None


def unreleased_changes(here):
    """What the package in `here` (a folder like this one) is built from that has changed, committed or not, since the
    commit that last changed debian/changelog: (that commit, its top entry's version, the paths changed, relative to
    `here`). The paths are empty when nothing has changed, or when the changelog's top entry is a new one not yet
    committed, which is the release they go in. None when git can't say: no git, or no checkout with the changelog in
    it.

    The package is root/, debian/'s maintainer scripts, the control file build.py writes, and the decoder builds (their
    source and build scripts are published beside it, but a new build of one means a new binary in decoder/out/<arch>/,
    its checksum recorded). A new file not yet added to git counts, as build.py would package it; __pycache__ and .DS_Store,
    which it leaves out, don't."""
    out = os.path.join(here, "decoder", "out")
    arches = sorted(a for a in os.listdir(out) if os.path.isdir(os.path.join(out, a))) if os.path.isdir(out) else []
    paths = ["root", "debian", ":(exclude)debian/changelog", "build.py", "remote", ":(exclude)remote/out", "pan/airbear-pan.c", "decoder/build-pan.sh",
             *(f"decoder/out/{a}" for a in arches)]

    def git(*args):
        return subprocess.run(["git", *args], cwd=here, capture_output=True, text=True, check=True).stdout

    try:
        commit = git("log", "-1", "--format=%H", "--", "debian/changelog").strip()
        if not commit:
            return None
        released = top_version(git("show", f"{commit}:./debian/changelog"))
        with open(os.path.join(here, "debian", "changelog")) as f:
            if top_version(f.read()) != released:
                return commit, released, []
        changed = git("diff", "--name-only", "--no-renames", "--relative", "-z", commit, "--", *paths).split("\0")
        changed += git("ls-files", "--others", "--exclude-standard", "-z", "--", *paths).split("\0")
    except (OSError, subprocess.CalledProcessError):
        return None
    return commit, released, sorted({path for path in changed if path and "__pycache__" not in path.split("/")
                                     and os.path.basename(path) != ".DS_Store"})


def refuse_unreleased(version, allowed):
    """Stops the build, before anything is written, if what the package is built from has changed since the version
    it would carry was released (unreleased_changes), unless `allowed` (--allow-unreleased); says why it can't tell."""
    found = unreleased_changes(HERE)
    if found is None:
        print(f"build.py: git can't say whether root/, debian/, build.py or the decoder builds have changed since "
              f"debian/changelog's {version} entry\n(no git, or this isn't a git checkout), so this package may have "
              f"changes {version} doesn't. Building it all the same.", file=sys.stderr)
        return
    commit, released, changed = found
    if not changed:
        return
    named = "".join(f"\n  {path}" for path in changed[:10]) + (f"\n  and {len(changed) - 10} more"
                                                                if len(changed) > 10 else "")
    if allowed:
        print(f"build.py: building {version} with changes it doesn't have (--allow-unreleased), since its entry "
              f"(commit {commit[:7]}):{named}\nDon't publish this package.", file=sys.stderr)
        return
    sys.exit(f"build.py: these have changed since debian/changelog was last changed (its {released} entry, commit "
             f"{commit[:7]}):{named}\nA package built now would carry them as {released}, which a receiver may have "
             f"already: apt there would call it\nthe newest and install nothing. Add an entry for them to the top of "
             f"debian/changelog (README, \"Releasing\"), or, for a\npackage that won't be published (to try on a Pi), "
             f"build with --allow-unreleased.")


def decoder_version(script, prefix=""):
    """The version (or, with a prefix, the revision) and checksum a build script names."""
    with open(os.path.join(DECODER, script)) as f:
        text = f.read()
    version = re.search(rf"^{prefix + '_REVISION' if prefix else 'VERSION'}=(\S+)", text, re.M).group(1)
    return version, re.search(rf"^{prefix + '_' if prefix else ''}SHA256=(\S+)", text, re.M).group(1)


def decoder_source(source, version, sha256, url, script, name="{source}-{version}.tar.gz"):
    """A decoder's source tarball, which is kept in the repository; downloaded and checked if it's missing."""
    path = os.path.join(DECODER, "out", name.format(source=source, version=version))
    if not os.path.exists(path):
        with urllib.request.urlopen(url.format(version=version)) as response, open(path, "wb") as f:
            shutil.copyfileobj(response, f)
    with open(path, "rb") as f:
        if hashlib.sha256(f.read()).hexdigest() != sha256:
            sys.exit(f"{path} doesn't match the checksum in {script}")
    return path


def file_entries(version, substitutions):
    """(path in the package, bytes, mode) for every file, in a stable order."""
    entries = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name == ".DS_Store":
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, ROOT)
            with open(full, "rb") as f:
                data = f.read()
            for key, value in substitutions.items():
                data = data.replace(key.encode(), value.encode())
            entries.append((rel, data, 0o755 if EXECUTABLE.match(rel) else 0o644))
    return entries


def decoder_files(path, installed):
    """(path in the package, bytes, mode) for a decoder: one binary, or a directory of them with its other files,
    each executable or not as the build left it."""
    if os.path.isfile(path):
        with open(path, "rb") as f:
            return [(installed, f.read(), 0o755)]
    entries = []
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name == ".DS_Store":
                continue
            full = os.path.join(dirpath, name)
            with open(full, "rb") as f:
                data = f.read()
            mode = 0o755 if os.stat(full).st_mode & 0o111 else 0o644
            entries.append((f"{installed}/{os.path.relpath(full, path)}", data, mode))
    return entries


def decoder_checksum(installed, files):
    """The SHA-256 of a decoder (decoder_files(path, installed)) as its build script prints it: of the binary, or for a
    directory of them, of its sha256sum listing (each file's checksum, two spaces and its path inside the directory, a
    line each, in byte order of the paths)."""
    if [path for path, _, _ in files] == [installed]:
        return hashlib.sha256(files[0][1]).hexdigest()
    listing = sorted((os.path.relpath(path, installed), hashlib.sha256(data).hexdigest()) for path, data, _ in files)
    return hashlib.sha256("".join(f"{digest}  {path}\n" for path, digest in listing).encode()).hexdigest()


def recorded_build(arch, name, script):
    """(path in the package, bytes, mode) for decoder/out/<arch>/<name>, the build decoder/<script> records
    (<ARCH>_BINARY_SHA256). Stops, saying which, if that build isn't the one recorded. Used for the third-party
    decoders and for PROGRAMS: a service's program is packaged by the same rule, or not at all."""
    installed = f"usr/lib/airbear/{name}"
    files = decoder_files(os.path.join(DECODER, "out", arch, name), installed)
    variable = f"{arch.upper()}_BINARY_SHA256"
    with open(os.path.join(DECODER, script)) as f:
        recorded = re.search(rf"^{variable}=(\S+)", f.read(), re.M)
    if not recorded:
        sys.exit(f"decoder/{script} records no checksum for decoder/out/{arch}/{name} ({variable}), so it can't "
                 f"be packaged")
    actual = decoder_checksum(installed, files)
    if actual != recorded.group(1):
        sys.exit(f"decoder/out/{arch}/{name} isn't the build decoder/{script} records: its SHA-256 is {actual}, "
                 f"not {recorded.group(1)}. Put back the build that was packaged, or check the new one and set "
                 f"{variable} in decoder/{script} to its checksum (the script prints it last).")
    return files


def built_decoders(arch):
    """(path in the package, bytes, mode) for every decoder and every PROGRAMS binary built for arch."""
    entries = []
    for name, _, script, *_ in DECODERS:
        entries += recorded_build(arch, name, script)
    for name, script, _source in PROGRAMS:
        entries += recorded_build(arch, name, script)
    return entries


def notice_files(tarballs):
    """(path in the package, bytes, mode) for the licensing records NOTICES names, from each source's tarball (the
    paths in tarballs)."""
    entries = []
    for source, wanted in NOTICES:
        found = set()
        with tarfile.open(tarballs[source]) as tar:
            for member in tar:
                path = member.name.partition("/")[2]
                match = next((w for w in wanted if path == w or (w.endswith("/") and path.startswith(w))), None)
                if member.isfile() and match:
                    found.add(match)
                    entries.append((f"usr/share/doc/{PACKAGE}/{source}/{path}", tar.extractfile(member).read(), 0o644))
        if missing := [w for w in wanted if w not in found]:
            sys.exit(f"{tarballs[source]} has no {', '.join(missing)} to install")
    return entries


def tar_xz(members, mtime):
    """members: (path, bytes or None for a directory, mode)"""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz", format=tarfile.GNU_FORMAT) as tar:
        for path, data, mode in members:
            info = tarfile.TarInfo("./" + path if path else ".")
            info.mtime = mtime
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mode = mode
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def with_directories(files):
    """The files, each preceded by the directories that lead to it, as dpkg expects."""
    members, seen = [("", None, 0o755)], set()
    for path, data, mode in files:
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            directory = "/".join(parts[:i]) + "/"
            if directory not in seen:
                seen.add(directory)
                members.append((directory, None, 0o755))
        members.append((path, data, mode))
    return members


def ar(members, mtime):
    out = io.BytesIO()
    out.write(b"!<arch>\n")
    for name, data in members:
        header = f"{name:<16}{mtime:<12}{0:<6}{0:<6}{100644:<8}{len(data):<10}`\n"
        out.write(header.encode("ascii"))
        out.write(data)
        if len(data) % 2:
            out.write(b"\n")
    return out.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Builds the AirBear receiver package and what to publish with it "
                                                 "into dist/.")
    parser.add_argument("--allow-unreleased", action="store_true",
                        help="build even though root/, debian/, build.py or the decoder builds have changed since "
                             "debian/changelog's top entry, for a package that won't be published")
    arguments = parser.parse_args(argv)
    changelog, version, mtime = changelog_version_and_time()
    refuse_unreleased(version, arguments.allow_unreleased)
    out = os.path.join(DECODER, "out")
    built_names = [name for name, *_ in DECODERS] + [name for name, *_ in PROGRAMS]
    arches = sorted(a for a in os.listdir(out)
                    if all(os.path.exists(os.path.join(out, a, name)) for name in built_names))
    if not arches:
        sys.exit("No decoders built yet: run decoder/build-readsb.sh, decoder/build-aiscatcher.sh, "
                 "decoder/build-dump978.sh, decoder/build-autorx.sh, decoder/build-acarsdec.sh, "
                 "decoder/build-dumpvdl2.sh, decoder/build-dsd-neo.sh and decoder/build-pan.sh on Raspberry Pi OS 12 "
                 "and copy out/<arch>/ here")
    decoders = {arch: built_decoders(arch) for arch in arches}

    # Build the Linux remote service from the locked Go module for each packaged architecture.
    # No installed service may refer to a missing executable.
    for arch in arches:
        subprocess.run([sys.executable, os.path.join(HERE, "remote", "build.py"), "--arch", arch,
                        "--version", version], check=True)
        remote = os.path.join(HERE, "remote", "out", arch)
        decoders[arch] += decoder_files(os.path.join(remote, "airbear-remote"), "usr/lib/airbear/airbear-remote")
        with open(os.path.join(remote, "licenses.txt"), "rb") as source:
            decoders[arch].append(("usr/share/doc/airbear-receiver/remote-licenses.txt", source.read(), 0o644))

    os.makedirs(DIST, exist_ok=True)
    substitutions = {"@VERSION@": version}
    tarballs = {}
    for name, source, script, url, placeholder in DECODERS:
        decoder_version_, sha256 = decoder_version(script)
        tarballs[source] = decoder_source(source, decoder_version_, sha256, url, script)
        substitutions[placeholder] = decoder_version_
    for source, script, url, placeholder, name in LIBRARIES:
        library_version, sha256 = decoder_version(script)
        tarballs[source] = decoder_source(source, library_version, sha256, url, script, name)
        substitutions[placeholder] = library_version
    for source, script, prefix, url in EXTRA_SOURCES:
        revision, sha256 = decoder_version(script, prefix)
        tarballs[source] = decoder_source(source, revision, sha256, url, script)
        substitutions[f"@{prefix}_REVISION@"] = revision
    notices = notice_files(tarballs)
    scripts = sorted({entry[2] for entry in DECODERS} | {entry[1] for entry in LIBRARIES}
                     | {entry[1] for entry in PROGRAMS})
    published = []
    remote_source = "airbear-remote-source.tar.xz"
    with tarfile.open(os.path.join(DIST, remote_source), "w:xz") as archive:
        for filename in sorted(os.listdir(os.path.join(HERE, "remote"))):
            if filename.endswith((".go", ".py", ".sql")) or filename in ("go.mod", "go.sum"):
                archive.add(os.path.join(HERE, "remote", filename), arcname="remote/" + filename)
    published.append(remote_source)
    for path in [*tarballs.values(), *(os.path.join(DECODER, name) for name in scripts + PATCHES),
                 os.path.join(HERE, "install.sh"),
                 *(os.path.join(HERE, source) for _name, _script, source in PROGRAMS)]:
        shutil.copy(path, DIST)
        published.append(os.path.basename(path))

    for arch in arches:
        build(arch, changelog, version, mtime, substitutions, decoders[arch] + notices)
        published += [f"{PACKAGE}_{version}_{arch}.deb", f"{PACKAGE}_{version}_{arch}.deb.sha256",
                      f"{PACKAGE}_{arch}.deb", f"{PACKAGE}_{arch}.deb.sha256"]
    removed = prune_dist(set(published))
    if removed:
        print("removed from dist/: " + ", ".join(removed))
    return 0


def prune_dist(keep):
    """File names this release did not just write are earlier packages or decoder sources. dist/ is the set that
    gets uploaded, so those go. A directory is left alone."""
    removed = []
    for name in sorted(os.listdir(DIST)):
        path = os.path.join(DIST, name)
        if os.path.isfile(path) and name not in keep:
            os.remove(path)
            removed.append(name)
    return removed


def build(arch, changelog, version, mtime, substitutions, extra):
    """extra: the decoders and licensing records, (path in the package, bytes, mode) each."""
    files = file_entries(version, substitutions)
    doc = f"usr/share/doc/{PACKAGE}"
    changelog_gz = gzip.compress(changelog.encode(), compresslevel=9, mtime=mtime)
    files.append((f"{doc}/changelog.Debian.gz", changelog_gz, 0o644))
    files += extra
    files.sort(key=lambda entry: entry[0])

    installed_size = sum((len(data) + 1023) // 1024 for _, data, _ in files) + len(files)
    control = CONTROL.format(package=PACKAGE, version=version, arch=arch, maintainer=MAINTAINER,
                             installed_size=installed_size)
    conffiles = "".join(f"/{path}\n" for path, _, _ in files if path.startswith("etc/"))
    md5sums = "".join(f"{hashlib.md5(data).hexdigest()}  {path}\n" for path, data, _ in files)

    control_members = [("control", control.encode(), 0o644), ("conffiles", conffiles.encode(), 0o644),
                       ("md5sums", md5sums.encode(), 0o644)]
    for script in MAINTAINER_SCRIPTS:
        with open(os.path.join(DEBIAN, script), "rb") as f:
            control_members.append((script, f.read(), 0o755))

    deb = ar([
        ("debian-binary", b"2.0\n"),
        ("control.tar.xz", tar_xz([("", None, 0o755)] + control_members, mtime)),
        ("data.tar.xz", tar_xz(with_directories(files), mtime)),
    ], mtime)

    versioned = os.path.join(DIST, f"{PACKAGE}_{version}_{arch}.deb")
    latest = os.path.join(DIST, f"{PACKAGE}_{arch}.deb")
    for path in (versioned, latest):
        with open(path, "wb") as f:
            f.write(deb)
        with open(path + ".sha256", "w") as f:
            f.write(f"{hashlib.sha256(deb).hexdigest()}  {os.path.basename(path)}\n")

    print(f"{versioned} ({len(deb)} bytes, {len(files)} files)")


if __name__ == "__main__":
    sys.exit(main())
