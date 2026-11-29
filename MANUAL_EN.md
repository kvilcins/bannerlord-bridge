# Bannerlord Bridge for Blender — user manual (v5.1.1)

The add-on takes a model from Blender to a Bannerlord mod: weight transfer from the body to armour with
bone profiles, glove morphs baked from the hand animation, materials with automatic texture hookup, LODs,
XML item generation and two delivery paths — direct export (no editor) and an FBX fallback.

Single file: `BannerlordAutoAddon-Blender-v3.py`.

---

## 0. Install

1. `Edit → Preferences → Add-ons → Install…` → pick the file.
2. Enable **Bannerlord Bridge**.
3. **Restart Blender completely.**
4. Check `N → Bannerlord`, the footer must show **v5.1.1**.

Work on a copy of the `.blend`: the add-on changes weights, adds shape keys and writes files into the mod.

---

## 1. The `Setup` tab

| Field | What to put |
|---|---|
| **Project** | short set name (`storm_blueknight`) |
| **Mod Root** | `...\Modules\<YourMod>` |
| **Asset folder** | sub-folder inside `Assets` |
| **Module Data** | `...\ModuleData` |
| **Export Root** | where FBX/textures/reports go (empty → `Mod Root/AssetSources/<project>`) |
| **Textures** | folder with `<material>_d/_s/_n` |
| **Template XML** | your `Items/*.xml` used to clone `<Item>` blocks |

**Auto-detect setup** finds the body (`human Mesh ref`), the armature, the hand rig and the texture folder.
The body line shows `bones 26/26, body regions: ...` as a sanity check.
If it is wrong: select the correct mesh → **Use active as body**.

Below is the **MAGIC BUTTON** with stage toggles (Setup / Weightpaint / Materials / Cloth / Morphs / LODs / Slim body).
It runs the chosen stages in order for every visible piece. Export stays a separate button.
Reference rigs (body, hand, slim) are hidden when the run finishes; **Show / hide reference rigs** on the
Weights tab brings them back.

**Textures**: the addon searches the Textures folder *and its subfolders*, and an image whose stored path no
longer exists is found again by file name next to that path. A material with no image at all still exports,
but with a flat 8×8 placeholder: the export then reports `PLACEHOLDER textures used: ...`.

---

## 2. The `Weights` tab

### 2.1 `WEIGHT PROFILE`

A profile is a set of bone rules. Precedence: **panel choice → memory on the object → auto-detection**.

| Profile | Rules |
|---|---|
| **Auto** | detected from name, materials, `Col` and geometry |
| **Body** | plain transfer |
| **Gloves** | no restrictions |
| **Boots** | legs + legs smoothed twice |
| **Helmet** | 100 % on `head`, other groups removed |
| **Shoulder 1: pauldrons** | no `head`, `spine*`, `pelvis`, legs, `*_upperarm_twist1` |
| **Shoulder 2: bicep + cloak** | no `head`/`neck`/`twist1`; **keeps** spine, clavicles, pelvis and legs; twist weights clamped; smoothing ×2 + legs ×2 |
| **Shoulder 3: long plates** | same as Shoulder 1 |
| **Cloak** | no `head`, twist or hands; spine + pelvis + legs; legs smoothed twice |

Controls:
* **Remember on object** — store the resolved profile on the mesh (unchecked = memory is ignored);
* **Max ray distance** — 0 = profile value; otherwise only transfer from nearby body points;
* **Twist radius** — 0 = profile value; otherwise twist weights further away are dropped.

### 2.2 `Split cloak (material -> *_clo)`

If the cloak is a separate material (`cloak`, `cape`, `fur`, `mantle`, `tassel`):

1. Select the piece.
2. Press the button — `<name>_clo` appears with the `Cloak` profile.
3. **Remove cloak from source** — also cut those faces out of the original.

This mirrors `shoulder_clo` / `bod_clo` from the finished file.

### 2.3 `TRANSFER WEIGHTS` and `Weight unweighted pieces`

Processes every visible piece (references and `bl_exclude` objects are skipped). Per piece:

```
profile → clear groups → Transfer Mesh Data with the profile ray/max_distance
        → remove forbidden bones → twist fill (type 2)
        → smoothing per profile + legs ×2
        → fill empty vertices → limit/normalize → armature modifier → verification
```

`weight_report.txt` lists profile, removed bones, twist, smoothing, `unweighted` and `max_inf`:

```
storm_blueknight_shoulder  shoulder_2  removed 3 bone(s): head, l_upperarm_twist1, r_upperarm_twist1; smooth x2
    verts=6302 groups=23 unweighted=0 max_inf=14 OK
```

A `N of M verts have no weights` warning means the profile does not fit the mesh
(e.g. `Shoulder 1` on a mesh with a cloak): switch to `Shoulder 2` or use **Split cloak**.

**Weight unweighted pieces** weights only the meshes that have no weights at all (for example boots after a
partial run). It is also the fix when the export stops with
`Handoff stopped — <piece>: N unweighted vertices`.

### 2.4 `CREATE SLIM VERSION` (body armour only)

The game swaps `<body>_slim` in automatically when the character uses a slim body, so the slim twin
needs **no item XML** — it is exported and packed as its own TPAC like every other piece.

```
weighted <body> → duplicate as <body>_slim → Armature = SlimMeshSkeleton
                → Convert to Mesh (bakes the slim shape, drops the modifier)
                → Armature = human_skeleton_notused
                → r/l_hand (+ finger0) weights moved to r/l_foretwist1, empty groups removed
                → LODs built from the finished slim mesh
```

The slim shape comes from the **pose** of `SlimMeshSkeleton` in the reference rigs (Pose Mode).
Rest/edit-mode scaling does not bake — only the pose does. The Magic Button runs this stage
automatically for the `_bod` piece ("Slim body" checkbox).

---

## 3. The `Morphs` tab

Morphs = 25 frames of the hand rig animation (frames 2..26 by default).

1. Select the gloves — or nothing: `*_glove` meshes are found automatically.
2. **Source** — the hand mesh (`HandMRef_Rigged`); **Use active as hand ref** overrides it.
3. **Make Morphs**.

Pipeline: the glove's own weights are cleared → hand weights transferred → the glove is temporarily bound
to the hand rig → 25 frames are baked into shape keys → weights return to `human_skeleton` →
`Morph_01..Morph_25` are written into the final mesh at value 0.

Verify: **Play morphs** (cycles in the viewport), `Step ◀ ▶`, **Check morphs** writes `morph_report.txt`
with `max_delta`, `mean_delta` and the closest / most different key pairs.

> `value = 0.000` is normal: the value is the influence, the data lives inside the key.

**Delete Morphs** removes `Morph*` keys.

---

## 4. The `Optimize` tab

* **Generate LODs** — after weights (LODs inherit groups). Ratios 0.8 / 0.4 / 0.2 / 0.1 / 0.05,
  Decimate sits before Armature.
* **Add Cloth Vertex Alpha** — `Col` attribute for cloth simulation (paint fixed spots black).
* **Batch Shrinkwrap**, **Remove Morphs / Vertex Col**.

---

## 5. The `Export` tab

### 5.1 Direct export (recommended)

**Export directly to Bannerlord**: close the game and the editor, then press the button.

Output:

```
AssetSources/<project>/   FBX, PNG, manifest.json, CHECKLIST.md, materials.csv, xml_snippets.txt
Assets/<project>/         <mesh>_geo.tpac, materials, textures
RuntimeDataCache/         geometry and texture RDCs
```

`Scan new asset files` is **not needed**. The blend-shape mode goes straight into the metadata:
`*_glove` → `as_morph_anim`, everything else → `as_vertex_anim`.

Limits: no cloth physics, no skeletal animations, no custom skeletons; in-game visual verification is on you.

### 5.2 FBX fallback

If direct export is not suitable, `AssetSources` still gets FBX files with the correct presets:

* pieces **with morphs** — hand preset (no modifiers, `mesh_smooth_type='FACE'`, tangents/triangles,
  `bake_anim=False`) → the FBX keeps blend shapes → the kit offers `as_morph_anim`;
* armour — armour preset (modifiers applied, `mesh_smooth_type='OFF'`, `bake_anim=True`) →
  the kit offers `as_vertex_anim`.

This path needs one **Scan new asset files** in the Resource Browser.

---

## 6. Recommended order

1. Copy the `.blend`.
2. `Setup` → fill the paths → **Auto-detect setup**.
3. `Weights`: profile `Auto` (or pick one); with a cloak → **Split cloak**.
4. **TRANSFER WEIGHTS** → read the report.
5. **Check** in the header (weights/textures/morphs).
6. `Optimize` → **Generate LODs**.
7. `Morphs` (gloves) → **Make Morphs** → **Play morphs**.
8. `Export` → **Export directly to Bannerlord** (or the FBX path + scan).

---

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| No panel | add-on not enabled / Blender not restarted |
| Wrong version | an old copy is enabled — disable both, enable one |
| Auto-detect picked the hand mesh as body | select `human Mesh ref` → **Use active as body** |
| Shoulder left without weights | `Shoulder 2` profile (with cloak) or **Split cloak** |
| Export: `Handoff stopped — ...: N unweighted vertices` | press **Weight unweighted pieces** on the `Weights` tab, then export again |
| Boots/piece stayed unweighted after a transfer | the mesh kept a foreign remembered profile — the add-on now ignores it; press **Weight unweighted pieces** |
| Helmet floats | `Helmet` profile (100 % head) |
| Huge morphs | old version (keys at value 1) — update |
| Identical morphs | **Check morphs** → read the reason (pin, relative_key, animation) |
| 25 morphs but nothing visible | clear the "Show only active shape key" pin; **Play morphs** |
| The kit does not see the files | direct export: check `manifest.json`; FBX path: `Scan new asset files` |

---

## 8. Reports

Everything goes to `Export Root/<Project>/`:

`weight_report.txt`, `morph_report.txt`, `validation.txt`, `materials.csv`, `manifest.json`,
`CHECKLIST.md`, `xml_snippets.txt`, `xml_missing.txt`.

---

## 5.3 Items in `items.xml` — automatic

No setup required:

* the item templates (body / boots / gloves / helmet / shoulder) are **built into the add-on**;
* on export the add-on clones them for every mesh and writes `<Item>` blocks into
  `ModuleData/items.xml` of the module set in `Mod Root` (the ModuleData folder is resolved automatically);
* the item `id` equals the mesh name (`storm_blueknight_bod`), `name` = "Storm Blueknight Bod";
* re-export updates blocks with the same ids and keeps a `.bak`.

The `Template XML` and `tpl_*` fields are **optional overrides** for custom templates.
Empty fields = built-in templates.

---

## 5.4 Re-exporting: only changed pieces

After the first export the add-on stores a fingerprint per piece in
`AssetSources/<project>/export_state.json`. The fingerprint covers geometry, UVs,
weights, morphs, transforms and materials with textures.

* **Only changed pieces** is enabled by default in `Export`.
* Nothing changed -> nothing is rewritten; the panel reports
  `All N piece(s) are unchanged`.
* Only the helmet changed -> only `storm_blueknight_helm_geo.tpac` (and its RDC)
  is rewritten; the panel reports `1 exported, 4 up to date`.
* **Clear Export Cache** forgets the fingerprints, so the next export rewrites everything.
* FBX backups, the manifest and `items.xml` are always refreshed - they are cheap.

---

## 5.5 Custom item names

The `Export` tab has an **ITEM NAMES** block with one field per slot:

* Body, Boots, Gloves, Helmet, Shoulder.

The text goes into the item's `name` in `items.xml` and is shown in game - for example
`Storm Blueknight Helmet`. An empty field means the automatic name
("Storm Blueknight Helm" and so on).

Special characters (`&`, `<`, `>`, `"`) are escaped automatically. The names are stored
in the `.blend` and applied on the next export; item ids never change.

---

## 5.6 PROJECT block: new module or existing one

One block with two tabs.

**New module**
* `Armour set name` - folder `Assets/<name>`;
* `Modules folder` - the game's Modules folder (filled automatically);
* `New module name` / `New module Id`;
* **CREATE MODULE** - creates the module and fills every path
  (`Mod Root`, `Module Data`, `Export Root`).

**Existing module** - to add a set to a module that already exists:
* `Module` - dropdown of your modules (vanilla ones are hidden);
* `...or folder` - for a module in a non-standard place;
* `Armour set name` - the new set, e.g. `blueknight_v2`;
* **USE THIS MODULE** - fills the module paths and reports which sets are already there
  (`Already in this module: ...`) so nothing is overwritten.

`Paths` - collapsible list of all paths inside the same block.

**Second set caveat:** item ids are Blender mesh names. Name the objects differently
(e.g. `v2_helmet`), otherwise the new items overwrite the first set's items in `items.xml`.

---

## Bracers instead of gloves

Some armour sets use forearm bracers in the glove slot. The add-on detects them
automatically: a `*_glove` mesh whose vertex weight mass on the hand, palm and
finger bones is below 25 % is treated as a bracer.

* the Magic Button skips morphs for it (there is no finger animation to bake);
* the generated item keeps `covers_hands="false"`, so the character's palms stay
  visible instead of disappearing;
* the Morphs tab shows a note when a bracer is detected.

No manual step is required - the detection runs inside the normal export.

## Alpha materials

Materials detected as transparent are exported with the material settings from the
Editor:

* Alpha Blend Mode: `factor`
* Alpha Test: 20
* Two Sided: on
* shader flags: `alpha_test`, `use_specular`, `disable_vertex_color_alpha` on,
  every other flag off (`do_not_use_alpha` off)

The option **Alpha cutout flags** in the Export tab turns this off when an older
material behaviour is needed. Opaque materials are not touched.

---

## Armour sets from collections

Put each armour set into its own collection. The collection name becomes the
project folder under `Assets/<set>` and `AssetSources/<set>`; spaces and special
characters are replaced with `_` (`armor 1` -> `armor_1`).

* hidden collections (eye icon or excluded in the Outliner) are ignored completely:
  they do not export, do not rename anything and do not add folders;
* a hidden set can stay in the file while another set is exported;
* empty collections and non-armour objects are ignored.

## Mesh names

Slot recognition is a substring match, so separators and camelCase do not matter:
`storm_xiangBod`, `storm_xiang_bod`, `storm_sumputousglove`, `StormHelm` all work.
The five slots are body (`bod`/`body`), gloves (`glove`/`gauntlet`), helmet
(`helm`/`helmet`), boots (`boot`) and shoulder (`shoulder`/`spaulder`/`pauldron`).

## Glove LODs

Gloves now get the same LOD chain as every other piece. The LODs are generated
before the morphs are baked, so they stay light and do not carry shape keys.

## Module creation

Creating a module only creates the module skeleton (`ModuleData`, `Assets`,
`AssetSources`, `EmAssetPackages`). Armour set folders are created at export from
the collection names, so a module can hold as many sets as needed.

---

## Cloth tab (Optimize)

* **ADD CLOTH VERTEX ALPHA** - adds the white `Col` byte-colour attribute (POINT
  domain) to the selected meshes; it is exported in the vertex stream as the
  vertex colour. Paint it to drive cloth transparency.
* **Remove Morphs / Vertex Col** - removes shape keys and `Col` from the selected
  meshes.
* **Apply Existing Morph Meshes** - converts separate `Morph_*` meshes that share
  the target vertex count into shape keys of the active mesh.
* **Batch Shrinkwrap** - for every `*_low` mesh adds a Shrinkwrap modifier that
  targets the matching `*_high` mesh.

MAGIC BUTTON with the Cloth stage enabled adds `Col` to every exported piece that
does not have it yet (already painted meshes are not touched).

---

## Adding a second armour set to an existing module

1. Open the model of the new set; put each set into its own collection.
2. `Setup > PROJECT > Existing module`, choose the module and press
   **USE THIS MODULE** (it fills Mod Root, ModuleData and AssetSources and never
   renames the project).
3. Press `AUTO-DETECT`, then `MAGIC BUTTON`.
4. Press `EXPORT TO BANNERLORD`.

The exporter writes only the new collection's folder under `Assets/` and
`AssetSources/`. The previously exported set keeps its TPAC/RDC files; only
`ModuleData/items.xml` is rewritten to contain both sets (a `.bak` is created).
Manifests, checklists, FBX backups and reports are refreshed per set on every
export, the geometry itself is only rewritten when its fingerprint changed.

## Reference rigs

...
