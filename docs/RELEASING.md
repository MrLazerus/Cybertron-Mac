# Making a release

For the owner of the release key. Each repository makes its own releases, so do this once in each of them.
The format of a release and what an installation checks are in [`SPEC.md`](../SPEC.md), section 11.

Nothing here happens by itself: the scripts make and check files, and you sign, tag and publish.

## Before the first release

- **The key.** An Ed25519 key that is used for nothing else, with a passphrase, and a copy of it in a safe
  place: `ssh-keygen -t ed25519 -C cybertron-release -f <path outside every repository>`. Its public half
  is a line of `vm/release-signers`, `release@cybertron ` followed by the first two words of the `.pub` file.
  Its fingerprint (`ssh-keygen -lf <key>.pub`) is in `tests/test_release_signers.py` and in `README.md`. The
  private half never goes into a repository, into `dist/` or into a chat.
- **Your own list of keys**, with only your key in it, next to the key. It tells you later whether something on
  GitHub is from you, without asking a file that also comes from GitHub:

  ```bash
  printf 'release@cybertron %s\n' "$(cat <key>.pub)" > <key>.signers
  ```

- **Python 3.12 with aiohttp**, the same as for the tests. The commands below use `.venv/bin/python`. The
  `python3` of macOS is too old, and the scripts say so.

## Steps

A release is called `vX.Y.Z`: a `v` and three plain numbers, such as `v0.2.0`, each with at most four digits and no
leading zero. Nothing may follow. `v0.2.0-test`, `v0.2.0-rc1`, `v0.2` and `0.2.0` are refused by `make_release.py`, and no
installation would accept such a release. For a trial, also use a plain number. Do not publish a trial on GitHub: every
installation would be offered it. And make it only on a machine that you can reset, because an installation remembers the
highest version it has accepted and refuses a lower one later.

1. **Prepare the code** on a branch, have it reviewed and merge it:
   - the same new version, without the `v`, in `common/cybertron_common/__init__.py`, `server/cybertron/__init__.py` and
     `programd/cybertron_programd/__init__.py`;
   - the release notes in `docs/releases/vX.Y.Z.md`: plain text, at most 20,000 characters. Users will see
     them before they upgrade;
   - `docs/releases/limits.json`, see [below](#which-versions-can-upgrade);
   - the signature of the team templates, only when they changed, see [below](#signing-the-team-templates);
   - `make test` and `make lint`.
2. **Tag the commit on `main` that was reviewed**, by its id, with an annotated tag. Your signature makes every
   installation run what is in this commit, and whoever can push to the repository can add to `main`. So look
   at what is there before you tag it, and before you run anything from it. Start with the last release, because
   you compare with it: [is it still yours?](#is-a-release-on-github-still-yours)

   ```bash
   git fetch --tags origin
   git log --oneline <last release>..origin/main
   git diff --stat <last release> <commit>
   git diff <last release> <commit>
   git merge-base --is-ancestor <commit> origin/main && echo "on main"
   git switch --detach <commit>
   git tag -a vX.Y.Z -m "Cybertron X.Y.Z" <commit>
   ```

   When a branch was squashed or rebased on the way to `main`, `<commit>` is the new one there, and
   `git diff <reviewed commit> <commit>` must show nothing you do not expect. A release that is not on `main`
   cannot be compared with the next one. For the first release, compare with the last commit you know. A
   commit or a tag that you do not know is a reason to stop.

   Do not push the tag yet: until then a mistake is easy to correct (`git tag -d vX.Y.Z`).
3. **Make the files.** This runs the earlier releases in the history of this one on data of the new version,
   which takes a few seconds for each of them.

   ```bash
   .venv/bin/python scripts/make_release.py vX.Y.Z
   ```

   Compare the commit it prints with the one you tagged. It stops when something is not in order, for example
   when there is a tag of a later version. It also stops when the layout of the installation changed, when a
   release from `min_from` on is not in the history of this one, or when an earlier version does not work with the
   new data. Such a release cannot be installed from the web. If that is intended, add
   `--manual "why, and what to do instead"`: these three are then not a reason to stop.

   The first time it leaves only `dist/host-bundle.tar`: the files for the computer outside the VM, which checks their signature
   itself. Look at what is in it (`tar -tvf dist/host-bundle.tar`), sign it, and run the same command again:

   ```bash
   ssh-keygen -Y sign -f <key> -n cybertron-host-bundle dist/host-bundle.tar
   .venv/bin/python scripts/make_release.py vX.Y.Z
   ```

   The second run checks that signature, puts both files into the tarball, and writes the manifest. Use the same options both times
   (`--manual`). Two rounds are necessary because the manifest covers the tarball, and the tarball contains this signature. If the
   tag has changed in between, it stops: empty `dist/` and start again.
4. **Sign.** ssh-keygen asks for the passphrase and writes `dist/manifest.json.sig`.

   ```bash
   ssh-keygen -Y sign -f <key> -n cybertron-release dist/manifest.json
   ```

5. **Check**, with the code that an installation uses:

   ```bash
   .venv/bin/python scripts/make_release.py --verify dist/
   ```

   The fingerprint it prints must be that of your key.
6. **Publish.** Push the tag, make a draft, look at it on GitHub, and only then publish it as the latest release:

   ```bash
   git push origin vX.Y.Z
   gh release create vX.Y.Z --verify-tag --draft --title "Cybertron X.Y.Z" --notes-file docs/releases/vX.Y.Z.md dist/*
   gh release edit vX.Y.Z --draft=false --latest
   ```

7. **Check what is published**, in the VM of a grid made from this version or a later one:

   ```bash
   cd /opt/cybertron && PYTHONPATH=common python3 -c '
   import tempfile
   from pathlib import Path
   from cybertron_common import release
   found = release.fetch_latest(release.parse_identity(Path("vm/release.json").read_bytes()),
                                release.parse_signers(Path("vm/release-signers").read_bytes()))
   with tempfile.TemporaryFile() as tarball:
       release.download_tarball(found.manifest, tarball)
   print(found.manifest.tag, found.signer.fingerprint)'
   ```

   It downloads all files and needs `ssh-keygen` (package `openssh-client`). The first time this also shows
   whether GitHub sends downloads only to `github.com` and `*.githubusercontent.com`, the two places the code
   accepts. If it says that an address is not allowed, no installation can download anything until that list is
   corrected.

Delete `dist/` when you are done; git ignores it. `git switch -` goes back to the branch you were on.

## Which versions can upgrade

`docs/releases/limits.json` is copied into every manifest. Its values stay as they are until there is a reason
to raise one; never lower them.

| Value | Meaning | Raise it when |
|---|---|---|
| `min_from` | the oldest version that may upgrade to this one directly | an older version does not work with the data of the new one: `make_release.py` checks every version from here on. Also after a manual release, to that release, when its manual steps must not be skipped |
| `min_updater` | the oldest installed updater that can install this release | the release needs something only a newer updater can do, for example a system file in a new place. That updater has to be in an earlier release, and installations that were only upgraded by hand since then do not have it yet (`--replace-release-key`) |
| `launcher_min` | the oldest Mac and Windows launchers that work with this version | the launcher and the grid have to change together |

A change that stores something new belongs in `change` in `scripts/check_compat.py`, otherwise the check says
nothing about it. Only the new version runs that part. `create` and `view` also run on the old version: add it
there when every version from `min_from` on knows it. Between releases you can run the check alone:
`.venv/bin/python scripts/check_compat.py`.

## Signing the team templates

The ready-made teams are in `server/cybertron/team_library_files/`. The texts there are the instructions of programs, so
they have a signature of their own: `index.json` names every file with its SHA-256, and you sign the index. An
installation made from a release offers no team when a file, the index or the signature does not fit, and
`make_release.py` stops. A copy that is not from a release may be unsigned; it says so.

Only when one of these files or the list in `scripts/make_templates.py` changed:

1. Raise `VERSION` in `scripts/make_templates.py` and write the index. This also removes the old signature.

   ```bash
   .venv/bin/python scripts/make_templates.py
   ```

2. Read what changed since the last release, `git diff <last release> -- server/cybertron/team_library_files`. Your
   signature says that these instructions are yours.
3. Sign the index, check it and commit `index.json` and `index.json.sig` together. The name after `-n` is not the one for
   releases: neither signature can be used for the other.

   ```bash
   ssh-keygen -Y sign -f <key> -n cybertron-templates server/cybertron/team_library_files/index.json
   .venv/bin/python scripts/make_templates.py --verify
   ```

The Mac and the Windows repository have the same files, so the same signature fits both. When `vm/release-signers` no
longer lists the key that signed the index, sign it again with one that is listed. While two keys are in use, the
signature of the second one can go in `index.json.sig2`.

## Is a release on GitHub still yours?

Somebody who gets into the GitHub account can move a tag and replace the files of a release. They cannot make
your signature. So check a release before you rely on its tag, with your own list of keys and not with the one in
the repository. For the files, use an empty folder outside the repository:

```bash
gh release download vX.Y.Z --pattern 'manifest.json*' --dir <folder>
```

```bash
ssh-keygen -Y verify -f <key>.signers -I release@cybertron -n cybertron-release -s <folder>/manifest.json.sig < <folder>/manifest.json
grep -E '"(tag|commit)"' <folder>/manifest.json
git rev-parse 'vX.Y.Z^{commit}'
```

It must say `Good "cybertron-release" signature`, the tag must be this one, and both commits must be the same.
Anything else is a reason to stop, and so is `would clobber existing tag` from `git fetch`: then a tag on GitHub
is not the one you had. During a change of keys, the signature of your key may be in `manifest.json.sig2`.

## A release that turns out to be bad

Publish a higher version. Do not delete the release or go back to the one before it: installations that have
seen the newer version refuse an older one.

## Keeping a release valid

A manifest expires 180 days after it was made. From then on installations say that they cannot confirm the
latest release, and offer no upgrade; everything else goes on working. If there is nothing new to release:

1. `git fetch --tags origin`. Download all files of the newest release into an empty `dist/`,
   `gh release download vX.Y.Z --dir dist`, and keep a copy of the folder until you are done. Then
   [check that it is still yours](#is-a-release-on-github-still-yours), with `dist` as the folder. Do this
   before you run anything from it: you are about to sign it again.
2. `git switch --detach vX.Y.Z`, because the keys that count are the ones in that release, and
   `.venv/bin/python scripts/make_release.py --refresh vX.Y.Z`. It checks the signature and that you have no tag of
   a later release, shows whose signature it was, changes only the expiry date, and removes the old signatures.
3. Sign and check as in steps 4 and 5, with every key that had signed it before.
4. Replace the manifest and its signatures: `gh release upload vX.Y.Z dist/manifest.json* --clobber`. Until all of
   them are there, installations say that there is no release, or that it is not signed or not signed correctly.
   If the upload stops halfway, run it again.

`--refresh` does not change the tarball, so the files for the computer are not signed again.

If GitHub refuses to replace them, the repository has "immutable releases" switched on. Then publish a patch
release instead.

## Changing the key

Installations trust the keys in the `vm/release-signers` they were installed with, and take over the list of
each release they install from the web. Any one of the listed keys is enough. So a new key has to arrive in a
release that the old key still signs. Every change of the file needs the same change in
`tests/test_release_signers.py` and `README.md`, and all of it in both repositories. Add a new key to your own
list of keys (`<key>.signers`) as well, and take a stolen one out.

To sign with a second key as well, write its signature to `manifest.json.sig2`:

```bash
ssh-keygen -Y sign -f <second key> -n cybertron-release < dist/manifest.json > dist/manifest.json.sig2
```

The files for the computer need the second signature as well, between the two runs of step 3:

```bash
ssh-keygen -Y sign -f <second key> -n cybertron-host-bundle < dist/host-bundle.tar > dist/host-bundle.tar.sig2
```

A Mac keeps its own copy of the list, with the same rules. `cybertron upgrade --replace-release-key SHA256:...` changes
it in the VM and on the Mac together.

| Situation | What to do |
|---|---|
| **Planned change** | 1. The next release lists the old and the new key and is signed with the old (`.sig`) and the new one (`.sig2`). 2. Sign every release with both for at least 12 months, so that an installation that skipped one can still check it. 3. The first release after that lists and uses only the new key. |
| **Key stolen or lost, with a second key in the list** | 1. The next release lists the second key and a new one, without the old one, and is signed with both. 2. Say in the release notes and in `README.md` that installations upgraded by hand keep trusting the old key. 3. Sign with both for 12 months. Until an installation has changed its keys, a thief who also controls the release page could reach it: announce the change. |
| **Key stolen, no second key** | As above, but the release lists only the new key and is signed with the old (`.sig`) and the new one (`.sig2`). The thief can do the same with a key of their own, so be quick. |
| **Every listed key lost**, or an installation that skipped the whole 12 months | The installation cannot check a release any more. It has to be upgraded by hand from a current folder with `provision.sh --replace-release-key <fingerprint>`, after comparing that fingerprint with one published outside the repository. When all keys are lost, make a release that lists only a new key and is signed with it, and say this in its notes. |

`--verify` names the earlier versions, from `min_from` on, that know no key of the new release. Stop signing with
the old key only when you accept that for all of them.

An installation upgraded by hand changes neither its keys nor its updater by itself. `provision.sh` says so when the
folder has other keys, and takes over both with `--replace-release-key SHA256:...[,SHA256:...]`, which must name exactly
the keys in `vm/release-signers` (`SPEC.md`, section 12).
