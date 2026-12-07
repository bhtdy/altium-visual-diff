# altium-visual-diff

Command line tool and Python library (`altium-visual-diff`) for diffing Altium Designer files under Git or Subversion. It is the diff engine for the
[altium-vcs-extension](https://github.com/bhtdy/altium-vcs-extension) Altium Designer plug-in, but works on its own.

Works with **Git** (including Git LFS) and **Subversion**, and gives you:

* **Diffs** of schematics (`.SchDoc`) and PCBs (`.PcbDoc`) in your browser:
  removed geometry in red, added in green, unchanged in grey. Switch between *Diff / Old / New*,
  flicker between revisions (`space`), jump between changed areas (`n` / `p`), and toggle PCB layers. The layer panel
  groups layers like Altium (Signal and Plane Layers, Component Layer Pairs, Mechanical Layers, Other Layers) and shows
  each layer's colour. Within a group the list is the draw order (top of the list is drawn in front; drag the ☰ handle
  to reorder, "Reset order" restores the Altium-style default, where overlays are drawn over copper). "Flip board" (`b`)
  mirrors the board to view it from the bottom so the bottom overlay reads correctly (and bottom layers are drawn in front),
  and "Layer colours in Diff mode" tints unchanged geometry with its layer colour instead of grey.
  Click a component in the drawing and the list on the right scrolls to its changes; click a component in that list and the drawing centres on it.
  Ctrl+F (or F3) opens a designator search in a schematic or board page: matches (exact first, then by prefix and substring) are selected and centred as you type, Enter / Shift+Enter move to the next / previous one and Esc closes the box. Dragging the drawing never selects its text.
  The toolbar has a tool palette: *Select* (`v`, the default: a click selects the component, a drag still pans) and *Pan* (`h`: clicks do
  nothing). With *Cross-reference* ticked, selecting a component in a schematic also selects it in the board of the same diff and the
  other way round (by designator): an already open tab of that document is updated, otherwise it is opened in a tab of its own (inside Altium when the report is shown by the Altium extension, which opens the tab itself; Altium's embedded browser would send `window.open` to the system browser). The checkbox is ticked by default. It needs
  the schematic and the board in one run (`altium-visual-diff diff`, or *Visual diff of all Altium files*).
  "Polygon pours" hides every polygon fill (solid regions and hatch tracks) when a pour buries the other changes; the change
  markers and Prev/Next then skip them too.
* **Object-level change lists** next to the drawing: components added/removed/moved/re-parametrised,
  net labels, ports, wires, PCB nets (track length, vias, pads), design rules.
* **Project files, output jobs, BOMs and library packages** (`.PrjPcb`, `.OutJob`, `.BomDoc`, `.LibPkg`, `.PrjPcbStructure`,
  `.DsnWrk`, `.PrjScr`, ...): these are text, but line diffs are noisy (inserting a sheet renumbers every `[DocumentN]` section). They are
  parsed into items with a stable identity instead: documents by path, parameters and variants by name, output job outputs and media by
  name, BOM components by unique id with their parameters split out, part choices by supplier and part number, BOM columns with their
  widths. The page lists what was added, removed or changed with old and new values, next to the text diff. Values that are rewritten on
  every save (the BOM date and file name) are ignored. Git already detects renames of these files, so they are not paired by content.
* **Project BOM diff** (`bom-diff [revision | A..B] [project | folder]`): a redline table of the components of every project in the
  folder, designator in column 1, with the quantity, item number, name, description, manufacturer and manufacturer part number. A changed
  value shows the old one struck through in red, an arrow and the new one in green (`CC0805-OLD` &rarr; `CC0805-NEW`), so a swapped part
  is one row; a new component is a green row, a removed one a red struck-through row. With *Group identical lines* ticked (the default) components that look the
  same and changed the same way share one row (`R3-R5`, quantity 3); unticked, every designator has its own row. Unchanged components are
  hidden until *Show unchanged lines* is ticked, and the columns can be resized by dragging the edge of a heading. The BOM is built from the project's
  schematic sheets (`.SchDoc` and `.Sch`); `=Parameter` and `=ProjectNum+'-01-'+ProjectRev` item numbers and comments are resolved from the
  component and project parameters. Graphical and "no BOM" parts are left out, mechanical ones are listed like Altium does. The sheets only
  name suppliers, so the manufacturer and its part number come from the part choices in the project's `.BomDoc`, found by the supplier part
  number (a part the BomDoc of one side does not know, because it was committed before the BomDoc was refreshed, takes its manufacturer from the BomDoc of the other side; if the supplier part number picks no choice, the manufacturer part most choices name is used). "Yageo" and "Yageo Group" count
  as one manufacturer. With no revision the pristine copy (HEAD, or BASE in Subversion) is compared with the working tree. `diff --bom` adds the BOM page of every project whose BOM differs to the report of a normal diff. Limits: no
  assembly variants (fitted / not fitted), no expansion of repeated sheets or channels, and no lifecycle, prices or stock (Altium looks those
  up online and does not store them in the project).
* **Re-saved libraries show only real changes.** Altium rewrites a whole library when one component changes: records come back in a different order, per-save ids (`UniqueID`, `IndexInSheet`, GUIDs) change, the font table is renumbered (`FontID=14` becomes `4` for the same font), and newer versions add a `PinVerticalMarginData` stream to every symbol. A component whose stored records are identical once those are ignored (and compared without regard to order) is not listed at all, and the object lists of the ones that remain name records by content (`Parameter Item Number`, `pad @ x=… y=…`), never by random id or position. Ignored: record order, `UniqueID`, `IndexInSheet`, `PrimitiveIndex`, GUIDs, format and reserved/padding bytes, 3D model ids and checksums, string-table indexes, the part last shown, and an all-zero pin margin stream. The list of changed components of a library pair is cached.
* **Rename tracking**: Altium files are compressed binaries (and LFS pointers), so git rarely detects renames. A deleted
  and an added document of the same kind are paired as a rename when they contain mostly the same components and nets
  (moving/renaming a file, across commits, or an unstaged rename in the working tree) and shown as `old -> new`.
* **Readable `git diff` output** for binary Altium files (text summary via a `textconv` driver).
* **Libraries** (`.PcbLib`, `.SchLib`): a library is never one big diff. The tool finds the footprints/symbols whose stored
  streams changed (from the raw OLE file, so it works on any library) and gives each its own diff page, with pad/pin
  and parameter changes listed. Changes that no drawing shows (3D models, stored properties) appear as text lines.
  `git diff` on a library prints the lossless text form of the whole library (`altium_visual_diff/libtext`, derived from the
  altium-text tool), including every field of pads, tracks, pins and so on.
* **Git LFS aware**: blobs that are LFS pointers are transparently resolved (local LFS store first,
  then `git lfs smudge` to fetch), for both sides of every diff.

Parsing and rendering is done by [altium-monkey](https://github.com/wavenumber-eng/altium_monkey)
(no Altium installation required). altium-visual-diff adds the Git/LFS/SVN plumbing, an element-level SVG diff
and the viewer. Alternatives evaluated: `vadmium/python-altium` (SchDoc only), `SunboX/altium-toolkit`
(JS), `issus/AltiumSharp` (libraries only), `akiselev/altium-cli` (Rust).

## Install

Requires Python 3.12+, Git and (for LFS) git-lfs.

```powershell
git clone https://github.com/bhtdy/altium-visual-diff
cd altium-visual-diff
python -m venv .venv
.\.venv\Scripts\pip install -e .[dev]
.\.venv\Scripts\python -m altium_visual_diff register
```

Nothing needs to be on `PATH`. `register` (run once per machine, no repo needed) adds a global git alias
`alias.altium` that points at this virtualenv's Python, so `git altium <command>` works in every Git repository
from any directory. Re-run it if you move or recreate the venv. Subversion has no alias mechanism: use
`python -m altium_visual_diff <command>` (or `pipx install -e .`, which puts an `altium-visual-diff` executable on `PATH`;
every `git altium <command>` below is also `altium-visual-diff <command>`).

## Git usage

```powershell
cd path\to\your\altium\repo
git altium init                # .gitattributes (LFS + diff driver), git lfs install, git config
git altium diff               # working tree vs index
git altium diff HEAD~1        # working tree vs a revision
git altium diff --cached      # staged changes
git altium diff main..feature -- PMU.PcbDoc
git altium compare old.PcbDoc new.PcbDoc
altium-visual-diff bom-diff HEAD~1 PMU/PMU.PrjPcb   # BOM of a project: a revision vs the working tree
altium-visual-diff diff --bom HEAD~1                # a normal diff that also lists the BOM comparison (--bom-in FOLDER limits the projects)
git difftool -t altium -y -- "*.SchDoc" "*.PcbDoc"
git diff                      # textual summaries of Altium files
```

`altium-visual-diff clean [--cache]` deletes the reports generated for the repository (they live in the git directory, or for Subversion in
`%LOCALAPPDATA%\AltiumVcs\svn\<id>`, so `git clean` does not touch them); `--cache` also deletes the caches.

`git difftool` starts the tool once per file. Calls that belong to one run share a single report: the first one finds the `git diff` that
difftool started (its arguments say which files will be compared), lists all the Altium files in one `index.html`, opens it once and keeps
it up to date, with each file marked *waiting*, *preparing the diff* or done (the page reloads itself until the last file is finished).
Without that parent process (or for a single file) every file gets a report of its own as before. Cross-reference between a schematic
and the board works across the files of one run.

Each run writes its report to a folder of its own under `<git-dir>\altium-diff\` (the newest 20 are kept; `--out` to choose a folder), so starting a second diff never replaces the pages of the first one and opened in your browser
(`--no-open` or env `ALTIUM_VCS_NO_OPEN=1` to suppress). If nothing visibly or structurally changed (for example
Altium re-saved a file), it just prints that and does not open the browser.

`git altium init` rewrites `.gitattributes` lines for `*.SchDoc` / `*.PcbDoc` to
`filter=lfs diff=altium merge=lfs -text` (and converts existing `*.Sch` / `*.Pcb` lines the same way), tracks other binary Altium/STEP files via LFS, and
configures `diff.altium.textconv` and `difftool.altium.cmd` (`--global` to write user config,
`--no-lfs` to skip LFS). It does not rewrite history; to move existing files into LFS use
`git lfs migrate import --include="*.SchDoc,*.PcbDoc" --everything`.

## Subversion

Inside a Subversion working copy the same commands work against SVN (the nearest `.git` or `.svn` folder decides; `ALTIUM_VCS_TYPE=git|svn`
forces one). It needs a Subversion command line client (`svn.exe` on `PATH`, in a TortoiseSVN/SlikSVN/VisualSVN folder, or `ALTIUM_VCS_SVN`).

```powershell
cd path\to\working\copy
python -m altium_visual_diff diff                 # local changes against the pristine copy (BASE)
python -m altium_visual_diff diff 120             # revision 120 against the working copy (also r120, HEAD, BASE, PREV, {2026-01-01})
python -m altium_visual_diff diff 120 130 -- board.PcbDoc   # between two revisions (120:130 and 120..130 work too)
python -m altium_visual_diff textdiff 120 130 -- sheet.SchDoc   # readable text form of the changes
python -m altium_visual_diff svn-init --auto-props   # svn:needs-lock on Altium files, and on new ones added with `svn add`
```

Content is read with `svn cat`, so the report and render caches, rename pairing (a moved document is a delete plus an add for
`svn diff`) and the per-component library diffs work as for Git. Reports and caches live in `%LOCALAPPDATA%\AltiumVcs\svn\<working copy>`.
Subversion has no LFS and no staging area (`--cached` is rejected); unversioned files are not compared.
## How the diff works

1. Both revisions are parsed and rendered to SVG. For PCBs both files are rendered in one shared
   coordinate frame (altium-monkey otherwise rebases each file to its own bounding box, which would
   shift every element when the board grows).
2. Leaf SVG elements are compared by geometry and style (ids, indices and other renumbered metadata are
   ignored), producing one SVG with `gad-same` / `gad-add` / `gad-rem` classes. Moved objects appear as
   removed + added.
3. A single self-contained HTML page per file embeds the SVG, a small pan/zoom viewer and the object-level
   change list. Theme (dark/light/auto) is chosen by `ALTIUM_VCS_THEME`.

## Speed

Rendering a big PCB is the expensive part, so nothing is done twice:

* **Rendered boards are cached by content** (`.git/altium-render-cache`, compressed, plus memory), together with the board's
  coordinate frame. A board that appears in several diffs (A→B, then B→C) is parsed and rendered once.
* **Finished report pages are cached per file/revision pair** (`.git/altium-diff-cache`), so repeating a diff takes about a
  second. `ALTIUM_VCS_NO_CACHE=1` bypasses both caches.
* **`git altium serve`** keeps one warm Python process (imports done, boards in memory) for local clients such as the Altium
  extension. It listens on 127.0.0.1 only, requires the token in `%LOCALAPPDATA%\AltiumVcs\worker.json`, and exits when idle for
  45 minutes or when the process that started it exits. The extension starts it automatically; `worker=off` in its settings
  disables that.
* Git start-up is costly on machines with endpoint protection, so a working-tree diff uses `git diff-index`/`diff-files`
  (no LFS clean filter run over modified boards), looks up the repository paths once, and runs rename detection only when
  a document was added or deleted. A modified working-tree file is cache-keyed by a hash of its content.
* Layers whose drawing did not change are not compared element by element.
* The fork [`altium-monkey-fast`](https://github.com/bhtdy/altium-monkey-fast) removes the renderer's O(layers x primitives)
  loop (5-8x faster). Clone it next to this repo and install it with `uv pip install -e ..\altium-monkey-fast`; the stock package still works, just slower.

## Limitations

* Supported: `.SchDoc` and `.PcbDoc`, plus legacy Altium `.Sch` / `.Pcb` files (same OLE format; accepted only
  when the content is recognised, so Eagle/KiCad files that share the extension are skipped), and `.SchLib` /
  `.PcbLib` libraries (see above). Schematic and PCB templates (`.SchDot`, `.PcbDot`) are treated like documents. Not supported: `.IntLib`, `.PcbDwf`, `.Harness`, 3D views or Draftsman files.
* Libraries: footprints are drawn for any PcbLib altium-monkey can read (its size limits are raised); several real
  SchLibs are rejected by altium-monkey (very many streams, unusual section keys). Those components are shown as a
  text diff instead of a drawing. A library with more than 300 changed components lists the first 300.
* Rendering fidelity is that of altium-monkey; fonts/rare primitives can differ from Altium.
* Large PCBs produce multi-megabyte report pages.
* `altium-monkey` is **AGPL-3.0-or-later**; consider that before distributing a combined work.
  The renderer is isolated in `altium_visual_diff/altium.py`, so another parser can be swapped in.

## Development

```powershell
.\.venv\Scripts\python -m pytest
```

Tests build synthetic documents with altium-monkey and exercise a real temporary Git repository with
Git LFS.
