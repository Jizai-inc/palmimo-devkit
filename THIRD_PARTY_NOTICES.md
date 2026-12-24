# Third-Party Notices

**What this list is.** The notices in this tree itemize the dependencies each
project here *declares*, classified by the license each distribution declares
for itself. They are not an inventory of everything an installed environment
ends up containing: a wheel can bundle third-party binaries that its own
metadata never mentions, and what follows records the ones that have been
found rather than asserting there are no others. A complete attribution for a
pre-installed image will be produced from the resolved lockfile as a separate
artifact rather than maintained here, and nothing here substitutes for it.

These notices cover the root workspace's direct dependencies and
weak-copyleft transitive dependencies. The [SDK notices](packages/palmimo_sdk/THIRD_PARTY_NOTICES.md)
also cover `dynamixel-sdk`, which the workspace root declares unconditionally
and the SDK declares in its `hardware` extra. The
[LeRobot integration notices](integrations/lerobot/THIRD_PARTY_NOTICES.md)
cover its separate workspace.

The dependencies are installed from PyPI. In the root workspace, `tqdm` is
subject to weak copyleft and `pathspec` (MPL-2.0) is used only by the dev
group through `mypy`. Separate third-party terms for material bundled in
Linux wheels for `x86_64` and `aarch64` appear under the corresponding
distribution in the notices.

## tqdm

Used by `scripts/diagnose_servos.py` for progress bars.

- License: **MPL-2.0 AND MIT**
- Source: https://github.com/tqdm/tqdm

The package is licensed per file, as stated in the `LICENCE` bundled with the
wheel and reproduced verbatim below. The paths are upstream's own and reflect
its historical layout — `tqdm/_tqdm.py` was renamed to `tqdm/std.py` and no
longer exists under that name:

- files `*` — MPL-2.0, 2015-2024 (c) Casper da Costa-Luis
- file `tqdm/_tqdm.py` — MIT, 2016 (c) [PR #96] on behalf of Google Inc.
- files `tqdm/_tqdm.py`, `README.rst`, `.gitignore` — MIT, 2013 (c) Noam
  Yorav-Raphael

MPL-2.0 is a file-level (weak) copyleft: it reaches only the MPL-covered files
themselves, not the code that imports them. tqdm is used unmodified, so §3.2's
obligation to publish modifications never arises, and this repository does not
distribute tqdm at all — it is installed from PyPI.

That last point stops holding for a pre-installed image (an SD card shipped
with the environment already populated is a distribution in Executable Form
under §3.2). Two conditions keep such an image compliant without any extra
work, and both are easy to break silently:

- **Keep the Python sources on the image.** `site-packages/tqdm/*.py` *is*
  Source Code Form, so an ordinary install satisfies §3.2(a) by construction.
  Shipping only `.pyc`, or a frozen bundle (PyInstaller, Nuitka) with sources
  stripped, removes that and re-arms the obligation.
- **Keep the wheel's license file on the image.** §3.1 requires the license
  notice to travel with the code, which here means leaving
  `tqdm-*.dist-info/LICENCE` in place rather than pruning `dist-info`
  directories to save space.
