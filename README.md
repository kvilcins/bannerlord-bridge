# Bannerlord Bridge for Blender

A Blender add-on that turns armour modelled in Blender into a working
Mount & Blade II: Bannerlord mod — and writes the game resources directly, so the
Modding Kit importer and its *Scan new asset files* step are not needed.

![Blender 5.0+](https://img.shields.io/badge/Blender-5.0%2B-orange)
![Platforms](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)
![Bannerlord 1.5.x](https://img.shields.io/badge/Bannerlord-1.5.x-blue)
![License MIT](https://img.shields.io/badge/license-MIT-green)

## Features

* **Automatic weight transfer** from the body reference with per-piece profiles:
  helmet is bound 100 % to `head`, pauldrons drop head/neck/spine, cloak-bearing
  shoulders keep the spine chain and legs, boots and cloaks get extra smoothing.
  Procedural twist weights keep the bicep layer alive.
* **Glove morphs** baked from the hand rig animation (25 frames → shape keys,
  `as_morph_anim` import mode written into the mesh resource).
* **Bracer detection**: a glove piece that barely follows the hand bones is a
  bracer. The Magic Button skips its morphs automatically, and the generated item
  keeps `covers_hands="false"` so the bare palms stay visible.
* **Alpha cutout profile**: materials with transparency get the Editor settings
  (Alpha Blend Mode `factor`, Alpha Test 20, Two Sided, `alpha_test` and
  `use_specular` on, `do_not_use_alpha` off) instead of being left unverified.
* **Materials and textures** converted to `pbr_metallic` resources with texture
  GUID links, alpha and two-sided detection.
* **LODs** with Decimate placed before the Armature modifier, so each piece is
  weighted once.
* **Item XML** generated automatically: new unique ids, `covers_body`,
  `covers_legs`, `covers_hands`, `hair_cover_type="all"`, custom display names.
* **Direct export**: geometry, materials, textures and caching are written as
  TPAC/RDC into the selected module — no editor round trip.
* **Incremental export**: only pieces whose mesh, weights, morphs, transforms or
  materials changed are rewritten; everything else keeps its resources.
* **One click prepare** (MAGIC BUTTON) and one click export.

## Requirements

* Blender **5.0 or newer** (tested on 5.0).
* Mount & Blade II: Bannerlord **1.5.x** installed through Steam (the add-on reads
  the Native skeleton and material templates from the game).
* Steam running when launching the game or the Modding Kit from the panel.

## Platform support

| System | Export | Steam detection | Open Game / Open Editor |
|---|---|---|---|
| Windows | yes | registry, libraries, drives | native launcher or Steam URL |
| Linux | yes | `~/.steam`, `~/.local/share/Steam`, library folders | Steam URL (`xdg-open`) |
| macOS | yes | `~/Library/Application Support/Steam` | Steam URL (`open`) |

The Blender side (weights, morphs, materials, item XML, TPAC/RDC writing) is pure
Python and runs everywhere. The game and the Modding Kit themselves are Windows
binaries: on Linux they run through Proton, on macOS through a compatibility layer,
so launching always goes through Steam. The Modding Kit editor is not needed for
this add-on - it writes the resources directly.

## Blender version support

The add-on requires **Blender 5.0+**: it uses the current mesh normal API
(`mesh.corner_normals`), color attributes and slotted actions. Version-sensitive
code is feature detected, so newer 5.x releases keep working unless Blender removes
an API. If a future version breaks something, the panel shows a warning instead of
failing silently.

## Installation

1. Download `BannerlordBridge-<version>.zip` from the releases page.
2. Blender → `Edit → Preferences → Add-ons → ⋮ → Install from Disk`.
3. Enable **Bannerlord Bridge**.
4. Restart Blender. The panel is at `N → Bannerlord`, the version is shown at the
   bottom of the Setup tab.

Remove any older copy of the add-on first — two installed copies make Blender load
the wrong one.

## Armour sets from collections

Every mesh collection in the scene is one armour set. The collection name becomes
the folder under `Assets/` and `AssetSources/` (`armor 1` -> `armor_1`). Objects in
a hidden collection are skipped, so an unfinished second set never affects the
export, the folder names or the item ids.

Mesh names only need the slot word: `storm_xiangBod`, `storm_xiang_bod` and
`storm_xiangbod` are all recognised, and so are `Glove`, `Boot`, `Helm` and
`Shoulder`.

## Quick start

1. Open your `.blend` (work on a copy).
2. `Setup → PROJECT`: either create a new module, or pick an existing module and
   give the new armour set a name.
3. `Setup → AUTO-DETECT` finds the body reference, the armature and the hand rig.
4. `Weights`, `Morphs`, `Materials`, `LODs` — or just press **MAGIC BUTTON** on the
   Setup tab to run them in order.
5. `Export → EXPORT TO BANNERLORD` (game and editor closed).
6. In the launcher tick the module and start the game; the generated items are in
   `ModuleData/items.xml` and can be spawned with the cheat console:
   `campaign.add_item_to_player_party storm_blueknight_bod`.

## Cloth tab

* **ADD CLOTH VERTEX ALPHA** writes a white `Col` byte-colour attribute (POINT
  domain) on the selected meshes. It travels into the exported vertex stream as
  the colour attribute; paint it to control cloth transparency in the shader.
* **Remove Morphs / Vertex Col** strips shape keys and `Col` from the selection.
* **Apply Existing Morph Meshes** turns separate `Morph_*` meshes with the same
  vertex count into shape keys of the active mesh.
* **Batch Shrinkwrap** adds a Shrinkwrap modifier from every `*_low` mesh to its
  `*_high` partner.

Cloth physics itself is defined in the game XML; the add-on supplies the vertex
colour and the mesh data it references.

## Panel overview

| Tab | Purpose |
|---|---|
| Setup | Project/module, textures, Magic Button, auto-detect and Check |
| Weights | Body reference, transfer, smoothing, limit and normalise |
| Morphs | Glove morphs, hand source, preview and report |
| Optimize | Cloth vertex colour, LODs, utility tools |
| Export | Item names, incremental export, progress, export, launchers |

## Adding a second armour set to an existing module

1. Open the new model in Blender (each set in its own collection).
2. `Setup > PROJECT > Existing module`: pick the module, press **USE THIS MODULE**.
3. `AUTO-DETECT` and **MAGIC BUTTON** as usual.
4. `EXPORT TO BANNERLORD`.

Only the new set's folder is written; the first set's TPAC/RDC stay untouched and
`items.xml` is merged (its old entries are kept, a `.bak` is written). Side files
(manifest, checklist, FBX backups, reports) are refreshed per set on every export.

## Incremental export

The first export stores a fingerprint per piece in
`AssetSources/<project>/export_state.json` (geometry, UVs, weights, morphs,
transforms, materials and texture timestamps). The next export rewrites only the
pieces whose fingerprint changed, or whose resource file is missing.
`Clear Export Cache` forces a full export.

## Generated files

```
Modules/<module>/
  Assets/<project>/          <mesh>_geo.tpac, materials, textures
  AssetSources/<project>/    FBX, PNG, manifest.json, CHECKLIST.md, materials.csv
  RuntimeDataCache/          geometry and texture RDC files
  ModuleData/items.xml       generated <Item> entries
```

## Project layout

```
PLUGIN/
  __init__.py                  add-on source (single package entry point)
  bannerlord_tpac_sdk.py       TPAC/RDC writer and reader
  bannerlord_tpac_config.py    writer configuration
  bannerlord_tw_formats.py     engine asset formats
  bannerlord_mesh_writer.py    metamesh/vertex stream writer
  bannerlord_blender_mesh.py   Blender mesh to metamesh conversion
  bannerlord_pngio.py          PNG/texture helpers
  refs/bannerlord_rigs.blend   bundled reference rigs
  LICENSE                      MIT
  THIRD_PARTY_NOTICES.md       licenses of bundled components
  MANUAL_EN.md                 full user manual
```

## Limitations

* Geometry, materials and item XML only: no cloth cooking, no skeletal
  animations, no custom skeletons.
* The game must be restarted after an export to reload the module resources.
* Item ids equal the exported mesh names, so a second armour set in the same
  module needs different object names (for example `v2_helmet`).

## Credits

* **GuglagEnabler, katdou** — the Blender add-on, workflow design and testing.
* **theartur2000** — [Bannerlord Editor-Free SDK](https://github.com/theartur2000/bannerlord-editor-free-sdk),
  the MIT-licensed implementation of the Bannerlord binary asset formats (TPAC, RDC,
  metamesh, texture cooking) used by the exporter.

## License

The project is MIT licensed — see [LICENSE](LICENSE).
The vendored asset-format modules keep the MIT license and copyright of
theartur2000; details and the full notice are in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and
[LICENSES/Bannerlord-Editor-Free-SDK-MIT.txt](LICENSES/Bannerlord-Editor-Free-SDK-MIT.txt).
