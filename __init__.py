"""Bannerlord Bridge for Blender.

Prepares armour for Mount & Blade II: Bannerlord and exports it straight into a
module as TPAC/RDC resources: weights, glove morphs, materials, LODs and item XML.
"""

bl_info = {
    "name": "Bannerlord Bridge (Weights / Materials / Export)",
    "author": "GuglagEnabler, katdou",
    "version": (5, 5, 8),
    "blender": (5, 0, 0),
    "category": "Object",
    "description": "Cross-platform Bannerlord armour add-on: weights, morphs, materials and direct TPAC/RDC export",
}

import bpy
import os
import re
import json
import shutil
import datetime
import subprocess
import struct
import uuid
import importlib
import sys

try:
    from . import platform_support as plat
except ImportError:
    import platform_support as plat

MIN_BLENDER = (5, 0, 0)


def detect_modules_folder():
    """Find the game's Modules folder through the environment or Steam."""
    forced = os.environ.get('BANNERLORD_DIR', '')
    if forced:
        modules = os.path.join(forced, 'Modules')
        if os.path.isdir(os.path.join(modules, 'Native')):
            return os.path.normpath(modules)
    return plat.find_modules_folder()


_DEFAULT_MODULES_FOLDER = detect_modules_folder()


def get_modules_folder(self):
    return self.get('new_module_parent', '') or _DEFAULT_MODULES_FOLDER


def set_modules_folder(self, value):
    self['new_module_parent'] = value


TEX_EXTS = ('.png', '.tga', '.tif', '.tiff', '.jpg', '.jpeg', '.dds', '.bmp')
LOD_RX = re.compile(r'^(?P<base>.+?)[._-]lod(?P<idx>\d*)$', re.IGNORECASE)
IMAGE_KIND_SUFFIX = {'d': ('_d', '-d', '.d'), 's': ('_s', '-s', '.s'), 'n': ('_n', '-n', '.n')}

DEFAULT_ALPHA_KEYWORDS = "alpha,opac,transp,feather,fur,hair,veil,net,cloth,ribbon"
DEFAULT_TWOSIDED_KEYWORDS = "cloak,cape,feather,fur,flag,banner,skirt,tassel,cloth,hair,veil,net,ribbon,pennant"
DEFAULT_EXCLUDE_RX = r"(?i)^(armature|.*\bref\b.*|.*_ref$|.*ref_.*|.*skeleton.*|handmref.*|human mesh.*)$"

FEET_TO_METERS = 0.3048
RAY_DISTANCE_DEFAULT = 5.0 * FEET_TO_METERS

STATUS_OK = 'OK'
STATUS_WARN = 'WARNING'

_tex_cache = {}


def log(msg):
    print("[BannerlordBridge] %s" % msg)


def adir(path):
    """Normalise a user path to an absolute one (keeps '' as '')."""
    if not path:
        return ""
    return os.path.normpath(bpy.path.abspath(path))


def ensure_dir(path):
    if path and not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)
    return path


def write_text(path, text):
    ensure_dir(os.path.dirname(path))
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)
    return path


def write_json(path, data):
    return write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


def force_object_mode():
    obj = bpy.context.object
    if obj is not None and getattr(obj, 'mode', 'OBJECT') != 'OBJECT':
        try:
            bpy.ops.object.mode_set(mode='OBJECT')
        except Exception as exc:  # pragma: no cover - UI only
            log("mode_set failed: %s" % exc)


def select_only(objects, active=None):
    view_layer = bpy.context.view_layer
    for ob in view_layer.objects:
        if ob.select_get():
            ob.select_set(False)
    for ob in objects:
        if ob is not None and ob.name in view_layer.objects:
            ob.select_set(True)
    view_layer.objects.active = active if active is not None else (objects[0] if objects else None)


def restore_selection(state):
    sel, active = state
    view_layer = bpy.context.view_layer
    for ob in view_layer.objects:
        if ob.select_get():
            ob.select_set(False)
    for ob in sel:
        try:
            ob.select_set(True)
        except ReferenceError:
            pass
    try:
        view_layer.objects.active = active
    except ReferenceError:
        pass


def save_selection():
    return [ob for ob in bpy.context.selected_objects], bpy.context.view_layer.objects.active


def override_ctx(active, selected):
    """Build a temp_override dict for operators that need active/selected.

    Only members that operators actually read are passed: overriding
    ``selected_editable_objects`` raises on some Blender builds, and the real
    selection is already set by ``select_only`` before the operator runs.
    """
    return dict(
        object=active,
        active_object=active,
        selected_objects=list(selected),
    )


def supported_kwargs(op, kwargs):
    """Drop keyword arguments the current Blender build does not know about."""
    try:
        rna = op.get_rna_type()
        allowed = {p.identifier for p in rna.properties if p.identifier != 'rna_type'}
    except Exception:
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in allowed}


PIECE_SLOT_TOKENS = (
    ('gloves', ('glove', 'gauntlet')),
    ('helmet', ('helm', 'helmet')),
    ('boots', ('boot',)),
    ('shoulder', ('shoulder', 'spaulder', 'pauldron')),
    ('body', ('bod', 'body')),
)


def safe_project_name(name):
    """Folder-safe armour set name: 'armor 1' -> 'armor_1'."""
    safe = re.sub(r'[^A-Za-z0-9_.-]+', '_', (name or '').strip())
    safe = safe.strip('._-')
    return safe or "project"


def mesh_set_name(obj):
    """Armour set name: the mesh collection the object lives in."""
    for collection in getattr(obj, "users_collection", ()) or ():
        if collection.name and collection.name != "Collection":
            return collection.name
    return ""


def piece_slot(name):
    """Armour slot from a mesh name: 'storm_xBod', 'storm_x_bod', 'storm_xbod'.

    Matching is a plain case-insensitive substring test, so underscores, dots,
    dashes and camelCase all work.
    """
    low = strip_lod(name)[0].lower()
    for slot, tokens in PIECE_SLOT_TOKENS:
        if any(token in low for token in tokens):
            return slot
    return None


def strip_lod(name):
    """'storm_bod_lod3' -> ('storm_bod', 3).  Non-LOD names -> (name, None)."""
    m = LOD_RX.match(name)
    if not m:
        return name, None
    idx = m.group('idx')
    return m.group('base'), (int(idx) if idx else 1)


def list_meshes(visible_only=True):
    out = []
    for ob in bpy.context.scene.objects:
        if ob.type != 'MESH':
            continue
        if visible_only:
            try:
                if not ob.visible_get():
                    continue
            except Exception:
                if ob.hide_viewport:
                    continue
        out.append(ob)
    return out


def compile_rx(pattern, default=None):
    try:
        return re.compile(pattern or default or "", re.IGNORECASE)
    except re.error as exc:
        log("bad regex %r: %s" % (pattern, exc))
        return re.compile(default or "$^")


def excluded_object(obj, cfg):
    if obj is None:
        return True
    if obj.get('bl_exclude'):
        return True
    if obj == cfg.body_ref or obj == cfg.armature:
        return True
    if getattr(cfg, 'hand_ref', None) is not None and obj == cfg.hand_ref:
        return True
    if cfg.armature is not None:
        for mod in obj.modifiers:
            if mod.type == 'ARMATURE' and mod.object is not None and mod.object != cfg.armature:
                return True
    if cfg.exclude_rx and compile_rx(cfg.exclude_rx, DEFAULT_EXCLUDE_RX).match(obj.name):
        return True
    return False


def armature_of(obj, cfg):
    """Armature that actually deforms this object (modifier wins over the panel setting)."""
    for mod in obj.modifiers:
        if mod.type == 'ARMATURE' and mod.object is not None:
            return mod.object
    if cfg.armature is not None:
        return cfg.armature
    for ob in bpy.context.scene.objects:
        if ob.type == 'ARMATURE':
            return ob
    return None


def resolve_transfer_armature(body, cfg):
    """Pick the armature whose bones match the body reference weights.

    A scene can hold several rigs (Bannerlord skeleton, hand rig, props rig), so the
    panel setting is only a hint: the modifier of the reference mesh and the bone-name
    overlap decide.
    """
    candidates = []
    for mod in body.modifiers:
        if mod.type == 'ARMATURE' and mod.object is not None:
            candidates.append(mod.object)
    if cfg.armature is not None:
        candidates.append(cfg.armature)
    for ob in bpy.context.scene.objects:
        if ob.type == 'ARMATURE':
            candidates.append(ob)
    groups = {vg.name for vg in body.vertex_groups}
    best_armature, best_score = None, -1
    for armature in candidates:
        score = len(groups & bone_names(armature))
        if score > best_score:
            best_armature, best_score = armature, score
    return best_armature, best_score


def bone_names(armature):
    if armature is None or armature.type != 'ARMATURE':
        return set()
    return {b.name for b in armature.data.bones}


BODY_REGIONS = {
    'pelvis': ('pelvis', 'hip', 'hips'),
    'thigh': ('thigh', 'upperleg', 'upper_leg', 'leg_upper'),
    'calf': ('calf', 'shin', 'lowerleg', 'lower_leg'),
    'foot': ('foot', 'ankle', 'toe'),
    'spine': ('spine', 'chest', 'torso', 'abdomen'),
    'neck': ('neck',),
    'head': ('head',),
    'clavicle': ('clavicle', 'shoulder'),
    'arm': ('upperarm', 'upper_arm', 'forearm', 'lower_arm', 'elbow'),
    'hand': ('hand', 'wrist', 'finger'),
}
CORE_REGIONS = ('pelvis', 'thigh', 'spine', 'head', 'hand')


def body_region_hits(group_names):
    """Which body regions a set of vertex group names covers."""
    low = {name.lower() for name in group_names}
    hits = set()
    for region, keywords in BODY_REGIONS.items():
        if any(keyword in name for name in low for keyword in keywords):
            hits.add(region)
    return hits


def dominant_name_prefix(meshes):
    """Most common `<project>_<part>` prefix in the scene (empty if there is none)."""
    counts = {}
    for obj in meshes:
        base, _lod = strip_lod(obj.name)
        parts = base.split('_')
        if len(parts) >= 2:
            key = "_".join(parts[:2]).lower()
            counts[key] = counts.get(key, 0) + 1
    if not counts:
        return ""
    key, count = max(counts.items(), key=lambda pair: pair[1])
    return key if count >= 3 else ""


def score_body_candidate(obj, armature, cfg, project_prefix=""):
    """Score a mesh as a weight source for the given armature.

    Returns (score, info) or None when the mesh cannot be a full-body reference.
    """
    groups = {vg.name for vg in obj.vertex_groups}
    if not groups:
        return None
    bones = bone_names(armature)
    matched = groups & bones if bones else set(groups)
    overlap = len(matched)
    if overlap < 4:
        return None
    regions = body_region_hits(matched)
    core = sum(1 for region in CORE_REGIONS if region in regions)
    if core < 3:
        return None                      # arms/hands only -> not a body reference
    score = overlap * 10 + core * 80 + len(regions) * 10
    if obj.get('bl_body_ref'):
        score += 5000                    # explicit user marking wins
    for mod in obj.modifiers:
        if mod.type == 'ARMATURE' and mod.object == armature:
            score += 60                  # the mesh is actually bound to this rig
    low = obj.name.lower()
    if any(key in low for key in ('reference', 'ref', 'human', 'body', 'skin')):
        score += 40
    if project_prefix:
        if low == project_prefix or low.startswith(project_prefix + "_"):
            score -= 120
        else:
            score += 20
    if strip_lod(obj.name)[1] is not None:
        score -= 400                     # LODs are never the source
    if obj.get('bl_exclude'):
        score -= 1000
    return score, {'overlap': overlap, 'regions': sorted(regions), 'core': core,
                   'groups': len(groups)}


def pick_body_and_armature(cfg):
    """Find (body_reference, armature) by bone overlap and skeleton coverage."""
    armatures = [ob for ob in bpy.context.scene.objects if ob.type == 'ARMATURE']
    meshes = [ob for ob in bpy.context.scene.objects if ob.type == 'MESH']
    prefix = dominant_name_prefix(meshes)
    best = None
    for obj in meshes:
        for armature in armatures:
            scored = score_body_candidate(obj, armature, cfg, prefix)
            if not scored:
                continue
            score, info = scored
            if best is None or score > best[0]:
                best = (score, obj, armature, info)
    if best is None:
        return None, None, {}
    info = dict(best[3])
    info['prefix'] = prefix
    info['score'] = best[0]
    return best[1], best[2], info


def texture_kind(name):
    """Guess d/s/n from a file name, an image name or a node/frame label."""
    if not name:
        return None
    stem = os.path.splitext(os.path.basename(name))[0].lower()
    for kind, suffixes in IMAGE_KIND_SUFFIX.items():
        for suf in suffixes:
            if stem.endswith(suf):
                return kind
    low = name.lower()
    for kind in ('d', 's', 'n'):
        if re.search(r'[_\-. ]%s(\.[a-z0-9]+)?$' % kind, low):
            return kind
    if re.search(r'\b(diffuse|diff|albedo|color|colour|base)\b', low):
        return 'd'
    if re.search(r'\b(specular|spec|gloss|metal|roughness)\b', low):
        return 's'
    if re.search(r'\b(normal|norm|bump)\b', low):
        return 'n'
    if low.strip() in ('d', 'diffuse', 's', 'spec', 'n', 'normal'):
        return low.strip()[:1]
    return None


def texture_tree(root, depth=3):
    """{lowercase file name: full path} for the folder and its subfolders.

    Textures often sit one level down (`<set>\\tex\\soldier\\*.png`), so a flat
    listing of the chosen folder used to miss every map.
    """
    root = adir(root)
    if not root or not os.path.isdir(root):
        return {}
    key = ('tree', root, depth)
    cached = _tex_cache.get(key)
    if cached is not None:
        return cached
    files = {}
    base_depth = os.path.normpath(root).count(os.sep)
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            if os.path.normpath(dirpath).count(os.sep) - base_depth >= depth:
                dirnames[:] = []
            for fname in filenames:
                if fname.lower().endswith(TEX_EXTS):
                    files.setdefault(fname.lower(), os.path.join(dirpath, fname))
    except OSError as exc:
        log("cannot walk %s: %s" % (root, exc))
    files = dict(sorted(files.items()))
    _tex_cache[key] = files
    return files


def find_texture_file(file_name, roots):
    """First real file with this name under any root (subfolders included)."""
    if not file_name:
        return ''
    wanted = os.path.basename(file_name).lower()
    for root in roots:
        path = texture_tree(root).get(wanted)
        if path:
            return path
    return ''


def find_textures_for(base_name, root, extra_roots=()):
    """Return {'d': filepath, 's': ..., 'n': ...} for a material base name."""
    found = {}
    if not base_name:
        return found
    base = base_name.lower()
    for root_dir in tuple(extra_roots) + (root,):
        if not root_dir:
            continue
        for fname, path in texture_tree(root_dir).items():
            stem, ext = os.path.splitext(fname)
            low = stem.lower()
            kind = texture_kind(fname)
            if not kind or kind in found:
                continue
            if low == base + "_" + kind or low == base + kind or low == base + "-" + kind:
                found[kind] = path
                continue
            if low.startswith(base) and low.endswith(kind) and len(low) - len(base) <= 3:
                found[kind] = path
        if len(found) == 3:
            break
    return found


def image_file_path(image, extra_roots=()):
    """Real file for an image datablock: stored path, else search by file name.

    Broken relative/stale paths are common after moving a project, so the file
    name is looked up next to the stored path and in the configured texture roots.
    """
    if image is None:
        return ''
    path = adir(image.filepath)
    if path and os.path.isfile(path):
        return path
    folder = os.path.dirname(path) if path else ''
    roots = ([folder] if folder and os.path.isdir(folder) else []) + [r for r in extra_roots if r]
    stem = os.path.splitext(os.path.basename(path or image.name))[0] or image.name
    names = []
    if path:
        names.append(os.path.basename(path))
    for ext in TEX_EXTS:
        names.append(stem + ext)
    for name in names:
        found = find_texture_file(name, roots)
        if found:
            log("textures: %s found by name in %s" % (name, os.path.dirname(found)))
            return found
    return ''


def _walk_tree_images(node_tree, out, depth=0):
    """Collect {kind: image} of a material and of every group it uses."""
    if node_tree is None or depth > 4:
        return out
    for node in node_tree.nodes:
        if node.bl_idname == 'ShaderNodeTexImage' and node.image is not None:
            kind = kind_from_node(node)
            if kind and kind not in out:
                out[kind] = node.image
        elif node.bl_idname == 'ShaderNodeGroup' and node.node_tree is not None:
            _walk_tree_images(node.node_tree, out, depth + 1)
    return out


def kind_from_node(node):
    """Decide d/s/n for an image node: label, name, parent frame, linked socket."""
    for text in (getattr(node, 'label', ''), node.name):
        kind = texture_kind(text)
        if kind:
            return kind
    parent = getattr(node, 'parent', None)
    hops = 0
    while parent is not None and hops < 4:
        label = (getattr(parent, 'label', '') or '').strip().lower()
        if label in ('d', 's', 'n'):
            return label
        parent = getattr(parent, 'parent', None)
        hops += 1
    for socket in node.outputs:
        for link in socket.links:
            name = link.to_socket.name.lower()
            if any(key in name for key in ('color', 'albedo', 'diffuse', 'base')):
                return 'd'
            if any(key in name for key in ('spec', 'metal', 'rough')):
                return 's'
            if any(key in name for key in ('normal', 'bump')):
                return 'n'
    return None


def image_nodes_from_material(mat):
    """{kind: image} already linked in the material (node groups included)."""
    if mat is None or mat.node_tree is None:
        return {}
    return _walk_tree_images(mat.node_tree, {})


def images_by_name(base_name):
    """Image datablocks named <base>_d/_s/_n (his files keep textures as images)."""
    out = {}
    if not base_name:
        return out
    lookup = {img.name.lower(): img for img in bpy.data.images}
    for kind in ('d', 's', 'n'):
        img = lookup.get(("%s_%s" % (base_name, kind)).lower())
        if img is not None:
            out[kind] = img
    return out


def image_for_mat(mat, kind, path):
    """Prefer the image datablock of the file, then load from disk."""
    if mat is not None:
        img = images_by_name(mat.name).get(kind)
        if img is not None:
            return img
    if path and os.path.isfile(path):
        return image_for(path, kind)
    return None


def image_alpha_fraction(img):
    """Fraction of pixels with alpha < 0.99 (None if it cannot be measured cheaply)."""
    try:
        import numpy as np
    except ImportError:
        return None
    try:
        width, height = img.size
        if not width or not height or width * height > 4_000_000:
            return None
        channels = img.channels
        if channels != 4:
            return 0.0
        buf = np.empty(width * height * channels, dtype=np.float32)
        img.pixels.foreach_get(buf)
        alpha = buf.reshape(-1, channels)[:, 3]
        return float((alpha < 0.99).mean())
    except Exception:
        return None


def image_has_alpha(path, threshold=0.005):
    """True when the diffuse really uses transparency (name-agnostic fallback)."""
    if not path or not os.path.isfile(path):
        return False
    try:
        img = bpy.data.images.load(path, check_existing=True)
    except Exception:
        return False
    fraction = image_alpha_fraction(img)
    return bool(fraction and fraction > threshold)


def material_flags(mat_name, cfg, tex):
    low = (mat_name or "").lower()
    alpha_kw = [k.strip() for k in (cfg.alpha_keywords or "").split(',') if k.strip()]
    two_kw = [k.strip() for k in (cfg.twosided_keywords or "").split(',') if k.strip()]
    alpha = any(k in low for k in alpha_kw)
    source = "name" if alpha else ""
    if not alpha and getattr(cfg, 'alpha_from_pixels', False) and tex.get('d'):
        if image_has_alpha(tex['d']):
            alpha = True
            source = "pixels"
    two_sided = any(k in low for k in two_kw)
    return {'alpha': bool(alpha), 'two_sided': bool(two_sided), 'alpha_source': source}


TRANSFER_DEFAULTS = dict(
    data_type='VGROUP_WEIGHTS',
    use_create=True,
    vert_mapping='POLYINTERP_NEAREST',
    use_auto_transform=False,
    use_object_transform=True,
    use_max_distance=False,
    layers_select_src='ALL',
    layers_select_dst='NAME',
    mix_mode='REPLACE',
    mix_factor=1.0,
)


def enum_ids(op, prop):
    try:
        return {item.identifier for item in op.get_rna_type().properties[prop].enum_items}
    except Exception:
        return set()


def coerce_enum(op, prop, value, fallbacks=()):
    """Return a value the running Blender build actually accepts."""
    ids = enum_ids(op, prop)
    if not ids or value in ids:
        return value
    for fallback in fallbacks:
        if fallback in ids:
            return fallback
    return value


def clear_vertex_groups(obj):
    for vg in list(obj.vertex_groups):
        obj.vertex_groups.remove(vg)


def ensure_armature_modifier(obj, armature):
    mod = None
    for m in obj.modifiers:
        if m.type == 'ARMATURE':
            mod = m
            break
    if mod is None:
        mod = obj.modifiers.new(name="Armature", type='ARMATURE')
    mod.object = armature
    mod.use_vertex_groups = True
    mod.use_bone_envelopes = False
    return mod


def transfer_one(body, piece, cfg, profile=None):
    """Run Object > Transfer Mesh Data with the documented (or profile) settings."""
    op = bpy.ops.object.data_transfer
    profile = profile or {}
    kwargs = dict(TRANSFER_DEFAULTS)
    ray = profile.get('ray_radius') or 0.0
    kwargs['ray_radius'] = float(ray) if ray else float(cfg.transfer_ray)
    max_distance = float(profile.get('max_distance') or 0.0)
    if max_distance > 0.0:
        kwargs['use_max_distance'] = True
        kwargs['max_distance'] = max_distance
    kwargs['layers_select_src'] = coerce_enum(op, 'layers_select_src', cfg.layers_src, ('ALL', 'ACTIVE'))
    kwargs['layers_select_dst'] = coerce_enum(op, 'layers_select_dst', cfg.layers_dst,
                                              ('NAME', 'INDEX', 'ACTIVE'))
    kwargs['vert_mapping'] = coerce_enum(op, 'vert_mapping', cfg.vert_mapping,
                                         ('POLYINTERP_NEAREST', 'NEAREST'))
    kwargs = supported_kwargs(op, kwargs)
    selected = [body, piece]
    select_only(selected, body)
    with bpy.context.temp_override(**override_ctx(body, selected)):
        try:
            op(**kwargs)
        except TypeError as exc:
            log("data_transfer args rejected (%s); retrying with minimal set" % exc)
            minimal = dict(data_type='VGROUP_WEIGHTS', use_create=True,
                           layers_select_src='ALL', layers_select_dst='NAME',
                           mix_mode='REPLACE', mix_factor=1.0,
                           use_object_transform=True,
                           ray_radius=cfg.transfer_ray)
            with bpy.context.temp_override(**override_ctx(body, selected)):
                op(**supported_kwargs(op, minimal))


def _python_smooth(obj, factor, repeat):
    """Fallback: laplacian smoothing of every vertex group (no operators)."""
    mesh = obj.data
    nbrs = [[] for _ in mesh.vertices]
    for edge in mesh.edges:
        a, b = edge.vertices
        nbrs[a].append(b)
        nbrs[b].append(a)
    groups = obj.vertex_groups
    if not groups:
        return
    for vg in groups:
        idx = vg.index
        weights = [0.0] * len(mesh.vertices)
        for vtx in mesh.vertices:
            for ge in vtx.groups:
                if ge.group == idx:
                    weights[vtx.index] = ge.weight
                    break
        for _ in range(max(1, int(repeat))):
            new = list(weights)
            for vi, weight in enumerate(weights):
                nb = nbrs[vi]
                if not nb:
                    continue
                avg = sum(weights[n] for n in nb) / len(nb)
                new[vi] = weight * (1.0 - factor) + avg * factor
            weights = new
        for vtx in mesh.vertices:
            w = weights[vtx.index]
            if w > 1e-5:
                vg.add([vtx.index], w, 'REPLACE')
            else:
                try:
                    vg.remove([vtx.index])
                except RuntimeError:
                    pass


_smooth_mode_logged = False


def smooth_one(obj, cfg):
    global _smooth_mode_logged
    if not obj.vertex_groups:
        return False
    kwargs = dict(group_select_mode='ALL', factor=cfg.smooth_factor,
                  repeat=cfg.smooth_repeat, expand=0.0)
    kwargs = supported_kwargs(bpy.ops.object.vertex_group_smooth, kwargs)
    selected = [obj]
    select_only(selected, obj)
    try:
        with bpy.context.temp_override(**override_ctx(obj, selected)):
            bpy.ops.object.vertex_group_smooth(**kwargs)
        return True
    except Exception as exc:
        if not _smooth_mode_logged:
            log("vertex_group_smooth needs another mode (%s); switching to Weight Paint" % exc)
            _smooth_mode_logged = True
    try:
        select_only([obj], obj)
        bpy.ops.object.mode_set(mode='WEIGHT_PAINT')
        try:
            bpy.ops.object.vertex_group_smooth(**kwargs)
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')
        return True
    except Exception as exc:
        log("vertex_group_smooth failed in Weight Paint too (%s); python fallback" % exc)
    _python_smooth(obj, cfg.smooth_factor, cfg.smooth_repeat)
    return True


def enforce_limit(obj, limit):
    """Hard guarantee: at most `limit` influences per vertex, renormalised."""
    groups = obj.vertex_groups
    if limit <= 0 or not groups:
        return 0
    trimmed = 0
    for vtx in obj.data.vertices:
        entries = [(ge.group, ge.weight) for ge in vtx.groups if ge.weight > 1e-5]
        if len(entries) <= limit:
            continue
        entries.sort(key=lambda pair: -pair[1])
        keep = entries[:limit]
        total = sum(weight for _, weight in keep) or 1.0
        for group_index, weight in keep:
            try:
                groups[group_index].add([vtx.index], weight / total, 'REPLACE')
            except (RuntimeError, IndexError):
                pass
        for group_index, _weight in entries[limit:]:
            try:
                groups[group_index].remove([vtx.index])
            except RuntimeError:
                pass
        trimmed += 1
    return trimmed


def postprocess_one(obj, cfg, limit=None):
    limit = limit if limit is not None else cfg.limit_total
    selected = [obj]
    select_only(selected, obj)
    with bpy.context.temp_override(**override_ctx(obj, selected)):
        if limit and limit > 0:
            try:
                bpy.ops.object.vertex_group_limit_total(group_select_mode='ALL', limit=limit)
            except Exception as exc:
                log("%s: limit_total failed %s" % (obj.name, exc))
        if cfg.clean_weights:
            try:
                bpy.ops.object.vertex_group_clean(group_select_mode='ALL', limit=cfg.clean_limit,
                                                  keep_single=True)
            except Exception as exc:
                log("%s: clean failed %s" % (obj.name, exc))
    if limit and limit > 0:
        trimmed = enforce_limit(obj, limit)
        if trimmed:
            log("%s: %d verts trimmed to %d influences" % (obj.name, trimmed, limit))
    if cfg.normalize:
        select_only(selected, obj)
        with bpy.context.temp_override(**override_ctx(obj, selected)):
            try:
                bpy.ops.object.vertex_group_normalize_all(group_select_mode='ALL', lock_active=False)
            except Exception as exc:
                log("%s: normalize failed %s" % (obj.name, exc))


def vertex_stats(obj):
    mesh = obj.data
    if not mesh or not mesh.vertices:
        return {'verts': 0, 'unweighted': 0, 'max_influences': 0, 'zero_groups': 0}
    used = set()
    unweighted = 0
    max_inf = 0
    for vtx in mesh.vertices:
        total = 0.0
        count = 0
        for ge in vtx.groups:
            if ge.weight > 1e-5:
                total += ge.weight
                count += 1
                used.add(ge.group)
        if total <= 1e-4:
            unweighted += 1
        if count > max_inf:
            max_inf = count
    return {
        'verts': len(mesh.vertices),
        'unweighted': unweighted,
        'max_influences': max_inf,
        'zero_groups': max(0, len(obj.vertex_groups) - len(used)),
    }


def verify_piece(obj, armature):
    stats = vertex_stats(obj)
    bones = bone_names(armature)
    stray = [vg.name for vg in obj.vertex_groups if bones and vg.name not in bones]
    mods = [m for m in obj.modifiers if m.type == 'ARMATURE']
    issues = []
    if stats['verts'] == 0:
        issues.append("empty mesh")
    if stats['unweighted']:
        issues.append("%d unweighted verts" % stats['unweighted'])
    if not mods:
        issues.append("no armature modifier")
    if stray:
        issues.append("groups not in armature: %s" % ", ".join(stray[:4]))
    if stats['max_influences'] > 14:
        issues.append("%d influences (14 is the practical ceiling)" % stats['max_influences'])
    stats['issues'] = issues
    stats['has_armature'] = bool(mods)
    stats['stray_groups'] = stray
    return stats


def target_objects(cfg):
    """Every visible mesh that can receive body weights (references excluded).

    The body reference, its armature, the hand rig and objects marked with
    bl_exclude are skipped by excluded_object(), so a single click weights all
    the visible armour pieces - no target selection in the panel.
    """
    out = []
    for ob in list_meshes(visible_only=True):
        if excluded_object(ob, cfg):
            continue
        if is_slim_name(ob.name):
            # Slim twins already carry the baked shape and the moved hand weights.
            continue
        if not ob.data or not ob.data.vertices:
            continue
        out.append(ob)
    out.sort(key=lambda o: o.name.lower())
    return out


HELMET_TOKENS = ('helm', 'helmet', 'bascinet', 'sallet', 'barbute', 'morion',
                 'kettle_hat', 'head_armor', 'headarmor', 'coif', 'casque')
HELMET_HEAD_RADIUS = 1.2
HELMET_HEAD_LOW = -0.9
HELMET_HEAD_CENTRE = -0.35


def fill_unweighted_weights(obj):
    """Copy the nearest weights onto vertices that ended up with no weights."""
    mesh = obj.data
    weighted = [vertex.index for vertex in mesh.vertices
                if any(element.weight > 1e-5 for element in vertex.groups)]
    if not weighted or len(weighted) == len(mesh.vertices):
        return 0
    try:
        from mathutils import kdtree
    except ImportError:
        return 0
    tree = kdtree.KDTree(len(weighted))
    for position, index in enumerate(weighted):
        tree.insert(mesh.vertices[index].co, position)
    tree.balance()
    filled = 0
    for vertex in mesh.vertices:
        if any(element.weight > 1e-5 for element in vertex.groups):
            continue
        _co, position, _distance = tree.find(vertex.co)
        source = mesh.vertices[weighted[position]]
        for element in source.groups:
            if element.weight <= 1e-5:
                continue
            obj.vertex_groups[element.group].add([vertex.index], element.weight, 'REPLACE')
        filled += 1
    return filled


def bone_lookup(armature, wanted):
    """Real bone name for a wanted one ('head' -> 'Head' / 'head_jnt') or None."""
    if armature is None or armature.type != 'ARMATURE' or not wanted:
        return None
    wanted = wanted.strip().lower()
    names = [bone.name for bone in armature.data.bones]
    for name in names:
        if name.lower() == wanted:
            return name
    for name in names:
        low = name.lower()
        if low.startswith(wanted + '_') or low.endswith('_' + wanted) or ('_%s_' % wanted) in low:
            return name
    return None


def covers_head_only(obj, armature):
    """True when the whole piece sits around the head bone (helmet, coif, crown)."""
    if armature is None or armature.type != 'ARMATURE' or not obj.data.vertices:
        return False
    bone = armature.data.bones.get(bone_lookup(armature, 'head') or "")
    if bone is None:
        return False
    matrix = armature.matrix_world.inverted() @ obj.matrix_world
    start = bone.head_local.copy()
    end = bone.tail_local.copy()
    direction = end - start
    length_sq = direction.length_squared
    if length_sq <= 1e-12:
        return False
    length = length_sq ** 0.5
    limit = length * HELMET_HEAD_RADIUS
    verts = obj.data.vertices
    step = max(1, len(verts) // 2000)
    lowest = 1.0
    highest = 0.0
    total = 0.0
    sampled = 0
    for index, vertex in enumerate(verts):
        if index % step:
            continue
        sampled += 1
        point = matrix @ vertex.co
        t = (point - start).dot(direction) / length_sq
        lowest = min(lowest, t)
        highest = max(highest, t)
        total += t
        closest = start + direction * max(0.0, min(1.0, t))
        if (point - closest).length > limit:
            return False
    centre = total / max(1, sampled)
    return (lowest >= HELMET_HEAD_LOW and centre >= HELMET_HEAD_CENTRE
            and (highest - lowest) * length <= limit * 2.4)


def helmet_head_bone(obj, armature):
    """Head bone when the piece is a helmet, else None.

    A helmet is never weight transferred: every vertex is bound 100% to the head
    bone.  It is recognised by name (helm/helmet/...) or, when the name says
    nothing, by geometry (the whole piece only wraps the head bone).
    """
    if armature is None:
        return None
    if not (any(token in obj.name.lower() for token in HELMET_TOKENS)
            or covers_head_only(obj, armature)):
        return None
    return bone_lookup(armature, 'head')


SHOULDER_TOKENS = ('shoulder', 'spaulder', 'pauldron')
SHOULDER_FORBIDDEN = ('head', 'neck')


def is_shoulder_armor(obj):
    """Shoulder armour is recognised by name (shoulder / spaulder / pauldron)."""
    name = obj.name.lower()
    return any(token in name for token in SHOULDER_TOKENS)


def strip_head_neck_weights(obj):
    """Shoulder armour must never follow the head or the neck: drop those groups."""
    removed = []
    for vg in list(obj.vertex_groups):
        if vg.name.lower().startswith(SHOULDER_FORBIDDEN):
            removed.append(vg.name)
            obj.vertex_groups.remove(vg)
    return removed


LEG_TOKENS = ('thigh', 'calf', 'shin', 'foot', 'ankle', 'toe')
PROFILE_CLOAK_TOKENS = ('cloak', 'cape', 'clo', 'fur', 'mantle', 'pelerine', 'tassel')
SHOULDER_NAME_TOKENS = ('shoulder', 'spaulder', 'pauldron')

WEIGHT_PROFILES = {
    'auto': dict(label="Auto (detect per piece)", exclude=(), max_distance=0.0, ray_radius=0.0,
                 smooth_passes=1, leg_smooth_passes=0, rigid_bone=None, twist_mask=None,
                 twist_fill=None, max_influences=None),
    'body': dict(label="Body", exclude=(), max_distance=0.0, ray_radius=0.0,
                 smooth_passes=1, leg_smooth_passes=0, rigid_bone=None, twist_mask=None,
                 twist_fill=None, max_influences=None),
    'gloves': dict(label="Gloves", exclude=(), max_distance=0.0, ray_radius=0.0,
                   smooth_passes=1, leg_smooth_passes=0, rigid_bone=None, twist_mask=None,
                   twist_fill=None, max_influences=None),
    'boots': dict(label="Boots (legs smoothed twice)", exclude=(), max_distance=0.0, ray_radius=0.0,
                  smooth_passes=1, leg_smooth_passes=2, rigid_bone=None, twist_mask=None,
                  twist_fill=None, max_influences=None),
    'helmet': dict(label="Helmet (100%% head)", exclude=(), max_distance=0.0, ray_radius=0.0,
                   smooth_passes=0, leg_smooth_passes=0, rigid_bone='head', twist_mask=None,
                   twist_fill=None, max_influences=None),
    'shoulder_1': dict(label="Shoulder 1: pauldrons only",
                       exclude=('head', 'spine', 'pelvis',
                                'l_upperarm_twist1', 'r_upperarm_twist1') + LEG_TOKENS,
                       max_distance=0.05, ray_radius=2.0,
                       smooth_passes=2, leg_smooth_passes=0, rigid_bone=None, twist_mask=None,
                       twist_fill=None, max_influences=None),
    'shoulder_2': dict(label="Shoulder 2: bicep layer + cloak",
                       exclude=('head', 'neck', 'l_upperarm_twist1', 'r_upperarm_twist1'),
                       max_distance=0.0, ray_radius=2.0, max_influences=14,
                       smooth_passes=2, leg_smooth_passes=2, rigid_bone=None,
                       twist_mask=dict(bones=('l_upperarm_twist', 'r_upperarm_twist'),
                                       radius=0.0, max_weight=0.5),
                       twist_fill=dict(bones=('l_upperarm_twist', 'r_upperarm_twist'),
                                       radius=0.2, max_weight=0.6)),
    'shoulder_3': dict(label="Shoulder 3: long plates, no bicep",
                       exclude=('head', 'spine', 'pelvis',
                                'l_upperarm_twist1', 'r_upperarm_twist1') + LEG_TOKENS,
                       max_distance=0.05, ray_radius=2.0,
                       smooth_passes=2, leg_smooth_passes=0, rigid_bone=None, twist_mask=None,
                       twist_fill=None, max_influences=None),
    'cloak': dict(label="Cloak (legs smoothed twice)",
                  exclude=('head', 'upperarm_twist', 'foretwist', 'hand',
                           'l_upperarm_twist1', 'r_upperarm_twist1'),
                  max_distance=0.0, ray_radius=3.0,
                  smooth_passes=1, leg_smooth_passes=2, rigid_bone=None, twist_mask=None,
                  twist_fill=None, max_influences=None),
}


def bone_matches(name, patterns):
    low = name.lower()
    for pattern in patterns:
        token = pattern.lower().strip()
        if not token:
            continue
        if token.endswith('*'):
            if low.startswith(token[:-1]):
                return True
        elif token.startswith('*'):
            if low.endswith(token[1:]):
                return True
        else:
            if low == token or token in low:
                return True
    return False


def leg_groups(obj):
    return [vg.name for vg in obj.vertex_groups if bone_matches(vg.name, LEG_TOKENS)]


def apply_profile_policy(obj, profile):
    """Remove forbidden bones; rigid-bind when the profile asks for it."""
    removed = []
    if profile.get('rigid_bone'):
        assign_rigid(obj, profile['rigid_bone'], clear_others=True)
        return removed
    exclude = tuple(profile.get('exclude') or ())
    if exclude:
        for vg in list(obj.vertex_groups):
            if bone_matches(vg.name, exclude):
                removed.append(vg.name)
                obj.vertex_groups.remove(vg)
    return removed


def _group_weights(obj, group_index):
    weights = [0.0] * len(obj.data.vertices)
    for vertex in obj.data.vertices:
        for element in vertex.groups:
            if element.group == group_index:
                weights[vertex.index] = element.weight
                break
    return weights


def smooth_specific_groups(obj, names, factor=0.5, repeat=1):
    """Laplacian smoothing of the named groups only (used for leg weights of a cloak)."""
    if not names:
        return 0
    mesh = obj.data
    neighbours = [[] for _ in mesh.vertices]
    for edge in mesh.edges:
        a, b = edge.vertices
        neighbours[a].append(b)
        neighbours[b].append(a)
    touched = 0
    for name in names:
        group = obj.vertex_groups.get(name)
        if group is None:
            continue
        weights = _group_weights(obj, group.index)
        for _ in range(max(1, int(repeat))):
            updated = list(weights)
            for index, weight in enumerate(weights):
                ring = neighbours[index]
                if not ring:
                    continue
                average = sum(weights[other] for other in ring) / len(ring)
                updated[index] = weight * (1.0 - factor) + average * factor
            weights = updated
        for vertex in mesh.vertices:
            value = weights[vertex.index]
            if value > 1e-5:
                group.add([vertex.index], value, 'REPLACE')
            else:
                try:
                    group.remove([vertex.index])
                except RuntimeError:
                    pass
        touched += 1
    return touched


def _bone_segments(armature, bone_names_, obj):
    from mathutils import Vector  # noqa: F401
    segments = []
    matrix = armature.matrix_world.inverted() @ obj.matrix_world
    for bone_name in bone_names_:
        bone = armature.data.bones.get(bone_name)
        if bone is None:
            continue
        segments.append((bone_name, bone.head_local.copy(), bone.tail_local.copy()))
    return segments, matrix


def _distance_to_segment(point, start, end):
    direction = end - start
    length_sq = direction.length_squared
    if length_sq <= 1e-12:
        return (point - start).length
    t = max(0.0, min(1.0, (point - start).dot(direction) / length_sq))
    return (point - (start + direction * t)).length


def assign_twist_weights(obj, armature, settings):
    """Small procedural twist influence on the bicep/sleeve area (his manual result)."""
    if not settings or armature is None:
        return 0
    bones = settings.get('bones') or ('l_upperarm_twist', 'r_upperarm_twist')
    raw_radius = settings.get('radius')
    radius = 0.2 if raw_radius is None else float(raw_radius)
    raw_weight = settings.get('max_weight')
    max_weight = 0.35 if raw_weight is None else float(raw_weight)
    segments, matrix = _bone_segments(armature, bones, obj)
    if not segments:
        return 0
    groups = []
    for bone_name, head, tail in segments:
        group = obj.vertex_groups.get(bone_name) or obj.vertex_groups.new(name=bone_name)
        groups.append((group, head, tail))
    touched = 0
    for vertex in obj.data.vertices:
        point = matrix @ vertex.co
        best = None
        for group, head, tail in groups:
            distance = _distance_to_segment(point, head, tail)
            if best is None or distance < best[0]:
                best = (distance, group)
        if best is None:
            continue
        distance, group = best
        if distance >= radius:
            continue
        weight = max_weight * (1.0 - distance / radius)
        if weight <= 1e-4:
            continue
        group.add([vertex.index], weight, 'REPLACE')
        touched += 1
    return touched


def mask_twist_weights(obj, mask, armature):
    """Clamp twist weights and optionally drop them far from the arm."""
    if not mask or armature is None:
        return {'removed': 0, 'max_distance': 0.0}
    bones = mask.get('bones') or ()
    raw_radius = mask.get('radius')
    radius = 0.0 if raw_radius is None else float(raw_radius)
    raw_weight = mask.get('max_weight')
    max_weight = 1.0 if raw_weight is None else float(raw_weight)
    segments, matrix = _bone_segments(armature, bones, obj)
    if not segments:
        return {'removed': 0, 'max_distance': 0.0}
    dropped = 0
    worst = 0.0
    for bone_name, head, tail in segments:
        group = obj.vertex_groups.get(bone_name)
        if group is None:
            continue
        for vertex in obj.data.vertices:
            weight = 0.0
            for element in vertex.groups:
                if element.group == group.index:
                    weight = element.weight
                    break
            if weight <= 1e-5:
                continue
            if radius > 0.0:
                distance = _distance_to_segment(matrix @ vertex.co, head, tail)
                if distance > radius:
                    group.remove([vertex.index])
                    dropped += 1
                    worst = max(worst, distance)
                    continue
            if weight > max_weight:
                group.add([vertex.index], max_weight, 'REPLACE')
    return {'removed': dropped, 'max_distance': worst}


def _has_cloak_material(obj):
    for slot in obj.material_slots:
        material = slot.material
        if material is not None and any(token in material.name.lower()
                                        for token in PROFILE_CLOAK_TOKENS):
            return True
    try:
        if hasattr(obj.data, "color_attributes") and obj.data.color_attributes.get("Col") is not None:
            return True
    except Exception:
        pass
    return any(token in obj.name.lower() for token in PROFILE_CLOAK_TOKENS)


def covers_bicep(obj, armature):
    """True when the mesh wraps the upper arm below the pauldron."""
    if armature is None:
        return False
    segments, matrix = _bone_segments(armature, ('l_upperarm_twist', 'r_upperarm_twist'), obj)
    for _name, head, tail in segments:
        direction = tail - head
        length = direction.length
        if length <= 1e-6:
            continue
        radius = max(length * 0.35, 0.03)
        hits = 0
        for vertex in obj.data.vertices:
            point = matrix @ vertex.co
            t = (point - head).dot(direction) / (length * length)
            if not (0.25 <= t <= 1.0):
                continue
            closest = head + direction * max(0.0, min(1.0, t))
            if (point - closest).length <= radius:
                hits += 1
        if hits > max(6, int(len(obj.data.vertices) * 0.02)):
            return True
    return False


def detect_piece_profile(obj, cfg, armature):
    """Guess the profile from the name, materials, vertex colours and geometry."""
    name = obj.name.lower()
    reasons = []
    if helmet_head_bone(obj, armature) is not None:
        return 'helmet', ["helmet by name/geometry"]
    if 'glove' in name:
        return 'gloves', ["name contains 'glove'"]
    if 'boot' in name:
        return 'boots', ["name contains 'boot'"]
    is_cloak = _has_cloak_material(obj)
    if is_cloak:
        reasons.append("cloak material / Col attribute")
    if any(token in name for token in SHOULDER_NAME_TOKENS):
        bicep = covers_bicep(obj, armature)
        if bicep:
            reasons.append("wraps the upper arm (bicep layer)")
        if is_cloak:
            return 'shoulder_2', reasons
        if bicep:
            return 'shoulder_3', reasons
        return 'shoulder_1', reasons or ["plain pauldron"]
    if is_cloak:
        return 'cloak', reasons
    return 'body', reasons or ["no specific signs"]


PROFILE_FAMILIES = {
    'body': 'body', 'gloves': 'gloves', 'boots': 'boots', 'helmet': 'helmet',
    'shoulder_1': 'shoulder', 'shoulder_2': 'shoulder', 'shoulder_3': 'shoulder',
    'cloak': 'cloak', 'auto': 'auto',
}


def resolve_piece_profile(obj, cfg, armature):
    """Panel choice > per-object memory (when enabled and sane) > auto-detection."""
    detected_key, reasons = detect_piece_profile(obj, cfg, armature)
    remembered = obj.get("bl_profile") if getattr(cfg, "profile_remember", True) else None
    if remembered in WEIGHT_PROFILES and remembered != 'auto':
        remembered_family = PROFILE_FAMILIES.get(remembered)
        detected_family = PROFILE_FAMILIES.get(detected_key)
        trust = remembered_family == detected_family
        if trust and remembered_family == 'shoulder' and remembered != detected_key:
            trust = False
        if trust:
            return remembered, WEIGHT_PROFILES[remembered], ["remembered on the object"]
        log("%s: remembered profile '%s' ignored, detected '%s'" % (
            obj.name, remembered, detected_key))
        reasons = reasons + ["stale memory '%s' ignored" % remembered]
    return detected_key, WEIGHT_PROFILES[detected_key], reasons


def split_cloak(context, obj, cfg, operator, remove_from_source=None):
    """Copy (or cut) the cloak-material faces into a separate `<piece>_clo` object."""
    if obj is None or obj.type != 'MESH':
        operator.report({'ERROR'}, "Select the piece that has a cloak material")
        return {'CANCELLED'}
    if remove_from_source is None:
        remove_from_source = bool(getattr(cfg, "split_remove_source", False))
    slots = [slot.material.name if slot.material else "" for slot in obj.material_slots]
    cloak_slots = [index for index, name in enumerate(slots)
                   if any(token in name.lower() for token in PROFILE_CLOAK_TOKENS)]
    if not cloak_slots:
        operator.report({'ERROR'},
                        "No cloak material found on '%s' (looked for: %s)"
                        % (obj.name, ", ".join(PROFILE_CLOAK_TOKENS)))
        return {'CANCELLED'}
    saved = save_selection()
    original_name = obj.name
    made = None
    try:
        collections = list(obj.users_collection) or [context.scene.collection]
        for polygon in obj.data.polygons:
            polygon.select = polygon.material_index in cloak_slots
        work = obj.copy()
        work.data = obj.data.copy()
        work.name = original_name + "_split_work"
        work.data.name = work.name
        for collection in collections:
            collection.objects.link(work)
        select_only([work], work)
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_mode(type='FACE')
        bpy.ops.mesh.separate(type='SELECTED')
        bpy.ops.object.mode_set(mode='OBJECT')
        pieces = [ob for ob in context.scene.objects
                  if ob.name.startswith(work.name) and ob is not work and ob.type == 'MESH']
        if not pieces:
            raise RuntimeError("nothing was separated - the cloak material has no faces")
        made = pieces[0]
        made.name = original_name + "_clo"
        made.data.name = made.name
        made["bl_profile"] = "cloak"
        bpy.data.objects.remove(work, do_unlink=True)
        if remove_from_source:
            select_only([obj], obj)
            for polygon in obj.data.polygons:
                polygon.select = polygon.material_index in cloak_slots
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_mode(type='FACE')
            bpy.ops.mesh.delete(type='FACE')
            bpy.ops.object.mode_set(mode='OBJECT')
    finally:
        restore_selection(saved)
    cfg.status = "cloak split: %s (%d verts)%s" % (
        made.name, len(made.data.vertices) if made else 0,
        ", removed from source" if remove_from_source else "")
    operator.report({'INFO'}, "Created %s (%d verts, profile 'cloak')" % (
        made.name, len(made.data.vertices)))
    return {'FINISHED'}


def apply_piece_weights(cfg, operator, piece, body, armature):
    """Weight one piece with its profile. Returns (ok, report line)."""
    if piece.data.users > 1:
        piece.data = piece.data.copy()
    profile_key, profile, reasons = resolve_piece_profile(piece, cfg, armature)
    profile = dict(profile)
    if cfg.profile_max_distance > 0.0:
        profile['max_distance'] = cfg.profile_max_distance
    if cfg.twist_radius > 0.0 and profile.get('twist_mask'):
        mask = dict(profile['twist_mask'])
        mask['radius'] = cfg.twist_radius
        profile['twist_mask'] = mask
    if cfg.profile_remember:
        piece["bl_profile"] = profile_key
    head_bone = helmet_head_bone(piece, armature) or profile.get('rigid_bone')
    stripped = []
    smoothed = 0
    filled_twist = 0
    twisted = {'removed': 0, 'max_distance': 0.0}
    if head_bone:
        assign_rigid(piece, head_bone, clear_others=True)
    else:
        clear_vertex_groups(piece)
        transfer_one(body, piece, cfg, profile)
        stripped = apply_profile_policy(piece, profile)
        if stripped:
            log("%s: removed %s" % (piece.name, ", ".join(sorted(stripped))))
        for _pass in range(max(1, int(profile.get('smooth_passes') or 1))):
            smooth_one(piece, cfg)
            smoothed += 1
        leg_passes = int(profile.get('leg_smooth_passes') or 0)
        if leg_passes:
            legs = leg_groups(piece)
            done_legs = smooth_specific_groups(piece, legs, cfg.smooth_factor, leg_passes)
            if done_legs:
                log("%s: smoothed %d leg group(s) x%d" % (piece.name, done_legs, leg_passes))
        if profile.get('twist_fill'):
            filled_twist = assign_twist_weights(piece, armature, profile['twist_fill'])
        if profile.get('twist_mask'):
            twisted = mask_twist_weights(piece, profile['twist_mask'], armature)
    filled = fill_unweighted_weights(piece)
    if filled:
        log("%s: filled %d vertex/vertices that lost all weights" % (piece.name, filled))
    postprocess_one(piece, cfg, profile.get('max_influences'))
    ensure_armature_modifier(piece, armature)
    stats = verify_piece(piece, armature)
    notes = []
    if head_bone:
        notes.append("100%% on %s" % head_bone)
    if stripped:
        notes.append("removed %s" % ", ".join(sorted(stripped)[:4]))
    if filled_twist:
        notes.append("twist fill %d vert(s)" % filled_twist)
    if twisted['removed']:
        notes.append("twist trimmed %d vert(s)" % twisted['removed'])
    if smoothed:
        notes.append("smooth x%d" % smoothed)
    if stats['verts'] and stats['unweighted'] > max(5, stats['verts'] * 0.05):
        notes.append("%d of %d verts have no weights" % (stats['unweighted'], stats['verts']))
        operator.report({'WARNING'}, "%s -> %d of %d verts have no weights" % (
            piece.name, stats['unweighted'], stats['verts']))
    line = "%-34s %-11s %s\n    verts=%6d groups=%3d unweighted=%5d max_inf=%d %s" % (
        piece.name, profile_key, "; ".join(notes), stats['verts'], len(piece.vertex_groups),
        stats['unweighted'], stats['max_influences'],
        ("! " + "; ".join(stats['issues'])) if stats['issues'] else "OK")
    return (not stats['issues']), line


def run_weight_transfer(context, operator, cfg):
    set_reference_visibility(cfg, False)
    body = cfg.body_ref
    if body is None or body.type != 'MESH':
        operator.report({'ERROR'}, "Pick a body reference mesh first")
        return {'CANCELLED'}
    armature, matched = resolve_transfer_armature(body, cfg)
    if armature is None:
        operator.report({'ERROR'}, "No armature found - pick it in the panel")
        return {'CANCELLED'}
    if cfg.armature is not armature:
        cfg.armature = armature

    pieces = target_objects(cfg)
    if not pieces:
        operator.report({'WARNING'}, "Nothing to transfer to: no visible armour piece found")
        return {'CANCELLED'}
    if not body.vertex_groups:
        operator.report({'ERROR'}, "Body reference has no vertex groups - nothing to transfer")
        return {'CANCELLED'}
    bone_set = bone_names(armature)
    known = [vg.name for vg in body.vertex_groups if not bone_set or vg.name in bone_set]
    if not known:
        operator.report({'ERROR'},
                        "Body groups do not match bones of '%s' - pick the right armature" % armature.name)
        return {'CANCELLED'}
    if matched < len(body.vertex_groups):
        log("armature '%s' matches %d of %d body groups" % (armature.name, matched, len(body.vertex_groups)))

    force_object_mode()
    saved = save_selection()
    wm = context.window_manager
    total = len(pieces)
    report_lines = []
    failures = 0
    try:
        wm.progress_begin(0, total)
        for index, piece in enumerate(pieces):
            wm.progress_update(index)
            try:
                ok, line = apply_piece_weights(cfg, operator, piece, body, armature)
                report_lines.append(line)
                if not ok:
                    failures += 1
            except Exception as exc:
                failures += 1
                report_lines.append("%-38s FAILED: %s" % (piece.name, exc))
                log("transfer %s failed: %s" % (piece.name, exc))
    finally:
        try:
            wm.progress_end()
        except Exception:
            pass
        restore_selection(saved)

    title = "WEIGHT TRANSFER REPORT  %s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    header = "source: %s\narmature: %s\nsettings: ray %.2f | %s | %s | %s | %s | factor %.2f\npieces: %d\n" % (
        body.name, armature.name, cfg.transfer_ray, cfg.vert_mapping,
        cfg.layers_src, cfg.layers_dst, TRANSFER_DEFAULTS['mix_mode'],
        TRANSFER_DEFAULTS['mix_factor'], total)
    text = title + "\n" + "-" * 80 + "\n" + header + "-" * 80 + "\n"
    text += "\n".join(report_lines) + "\n"
    report_objects = [ob for ob in list_meshes(visible_only=True)
                      if not excluded_object(ob, cfg) and piece_slot(ob.name)]
    for path in write_report_files(cfg, report_objects, "weight_report.txt", text):
        log("report: %s" % path)
    log("\n" + text)
    operator.report({'WARNING'} if failures else {'INFO'},
                    "Weights transferred to %d piece(s), %d warnings - see console" % (total, failures))
    return {'FINISHED'}


def ratio_chain(base_ratio, count):
    ratios = []
    ratio = float(base_ratio)
    for _ in range(max(0, int(count))):
        ratios.append(max(0.001, ratio))
        ratio *= 0.5
    return ratios


def existing_lods_for_base(base_name):
    """Return generated LOD objects for one base, including Blender's .001 name suffixes."""
    pattern = re.compile(r'^%s_lod\d+(?:\.\d{3})?$' % re.escape(base_name), re.IGNORECASE)
    return [obj for obj in bpy.data.objects
            if obj.type == 'MESH' and pattern.match(obj.name)]


def make_lods(context, base_obj, cfg, operator):
    if base_obj is None or base_obj.type != 'MESH':
        operator.report({'ERROR'}, "Select a mesh first")
        return {'CANCELLED'}
    base_name, base_lod = strip_lod(base_obj.name)
    if base_lod is not None:
        operator.report({'ERROR'}, "Select the base mesh, not one of its LODs")
        return {'CANCELLED'}
    saved = save_selection()
    made = []
    removed = 0
    try:
        for old_lod in existing_lods_for_base(base_name):
            bpy.data.objects.remove(old_lod, do_unlink=True)
            removed += 1
        for index, ratio in enumerate(ratio_chain(cfg.lod_base_ratio, cfg.lod_count), start=1):
            dup = base_obj.copy()
            dup.data = base_obj.data.copy()
            if dup.data.shape_keys is not None:
                dup.shape_key_clear()
            if dup.animation_data:
                dup.animation_data_clear()
            dup.name = "%s_lod%d" % (base_obj.name, index)
            dup.data.name = dup.name
            collections = list(base_obj.users_collection) or [context.scene.collection]
            for col in collections:
                col.objects.link(dup)
            armature_mods = []
            for mod in list(dup.modifiers):
                if mod.type == 'ARMATURE':
                    armature_mods.append((mod.name, mod.object,
                                          getattr(mod, 'use_vertex_groups', True),
                                          getattr(mod, 'use_bone_envelopes', False)))
                    dup.modifiers.remove(mod)
            dec = dup.modifiers.new("Decimate", 'DECIMATE')
            dec.decimate_type = 'COLLAPSE'
            dec.ratio = ratio
            for mod_name, target, use_vg, use_env in armature_mods:
                arm_mod = dup.modifiers.new(mod_name or "Armature", 'ARMATURE')
                arm_mod.object = target
                arm_mod.use_vertex_groups = use_vg
                arm_mod.use_bone_envelopes = use_env
            made.append(dup)
        message = "Created %d LODs (%s)" % (
            len(made), ", ".join("%.2f" % r for r in ratio_chain(cfg.lod_base_ratio, cfg.lod_count)))
        if removed:
            message += "; replaced %d existing LOD(s)" % removed
        operator.report({'INFO'}, message)
        if base_obj is not None:
            arm = armature_of(base_obj, cfg)
            if arm is not None:
                for dup in made:
                    ensure_armature_modifier(dup, arm)
    finally:
        restore_selection(saved)
    return {'FINISHED'}


SLIM_SUFFIX = "_slim"
SLIM_ARM_NAME = "SlimMeshSkeleton"
SLIM_BODY_RX = re.compile(r'(?:^|[._\-])(?:bod|body)(?:[._\-]|$)', re.IGNORECASE)
HAND_SIDES = ("r", "l")


class SlimError(RuntimeError):
    """A slim body cannot be produced; the text is shown in the operator report."""


class _SilentOperator:
    """Fallback reporter so the pipeline also runs without a UI operator."""

    def report(self, level, message):
        log(message)


def is_slim_name(name):
    return strip_lod(name)[0].lower().endswith(SLIM_SUFFIX)


def is_body_armour(obj):
    """Only the body piece gets a _slim twin; hands, boots and helmets never do."""
    if obj is None or obj.type != 'MESH':
        return False
    base = strip_lod(obj.name)[0]
    if base.lower().endswith(SLIM_SUFFIX):
        return False
    return piece_slot(base) == 'body'


def slim_objects_for(base_name):
    """Existing _slim copies of one body armour, their LODs included."""
    pattern = re.compile(r'^%s%s(?:[._\-]lod\d+)?(?:\.\d{3})?$' % (
        re.escape(base_name), re.escape(SLIM_SUFFIX)), re.IGNORECASE)
    return [ob for ob in bpy.data.objects if ob.type == 'MESH' and pattern.match(ob.name)]


def find_slim_armature(cfg=None):
    """The slim skeleton shipped with the reference rigs (never the human armature)."""
    human = getattr(cfg, 'armature', None) if cfg is not None else None
    if human is None:
        human = bpy.data.objects.get(REFS_BODY_ARM)
    candidates = [ob for ob in bpy.context.scene.objects
                  if ob.type == 'ARMATURE' and ob != human]
    for ob in candidates:
        if ob.name == SLIM_ARM_NAME:
            return ob
    for ob in candidates:
        if 'slim' in ob.name.lower():
            return ob
    return None


_ref_hide_suppressed = False


def reference_objects(cfg):
    """Reference rig objects: never exported, only clutter the viewport."""
    objects = []
    hand = getattr(cfg, 'hand_ref', None)
    extras = [cfg.body_ref, cfg.armature, hand, find_slim_armature(cfg)]
    if hand is not None:
        extras.extend(mod.object for mod in hand.modifiers
                      if mod.type == 'ARMATURE' and mod.object is not None)
        if hand.parent is not None and hand.parent.type == 'ARMATURE':
            extras.append(hand.parent)
    for ob in extras:
        if ob is not None and ob not in objects:
            objects.append(ob)
    return objects


def set_reference_visibility(cfg, hidden):
    """Hide or show the reference rigs; returns how many objects changed."""
    changed = 0
    for ob in reference_objects(cfg):
        try:
            if ob.hide_get() == hidden:
                continue
            ob.hide_set(hidden)
            changed += 1
        except RuntimeError:
            continue
    return changed


def vertex_group_by_bone(obj, bone_name):
    """Vertex group by exact bone name, then by the bip01_/DCC prefix variant."""
    def normalise(text):
        return re.sub(r'[^a-z0-9]', '', text.lower())
    wanted = normalise(bone_name)
    for group in obj.vertex_groups:
        if normalise(group.name) == wanted:
            return group
    for group in obj.vertex_groups:
        if normalise(group.name).endswith(wanted):
            return group
    return None


def move_hand_weights(obj):
    """Hand vertices follow foretwist1 so the hidden shrunk hand cannot move."""
    moved, removed = 0, []
    for side in HAND_SIDES:
        sources = [group for group in (vertex_group_by_bone(obj, side + '_hand'),
                                       vertex_group_by_bone(obj, side + '_finger0'))
                   if group is not None]
        if not sources:
            continue
        target = vertex_group_by_bone(obj, side + '_foretwist1')
        if target is None:
            target = obj.vertex_groups.new(name=side + '_foretwist1')
        for vertex in obj.data.vertices:
            hand_weight, twist_weight = 0.0, 0.0
            for element in vertex.groups:
                if element.group == target.index:
                    twist_weight = element.weight
                elif any(element.group == source.index for source in sources):
                    hand_weight += element.weight
            if hand_weight <= 1e-6:
                continue
            target.add([vertex.index], min(1.0, twist_weight + hand_weight), 'REPLACE')
            for source in sources:
                source.remove([vertex.index])
            moved += 1
        for source in sources:
            if not any(element.group == source.index and element.weight > 0.0
                       for vertex in obj.data.vertices for element in vertex.groups):
                removed.append(source.name)
                obj.vertex_groups.remove(source)
    return moved, removed


def _mesh_extents(obj):
    """Width (X) and depth (Y) of the rest mesh: the axes a slim body narrows."""
    if not obj.data.vertices:
        return (0.0, 0.0)
    xs = [vertex.co.x for vertex in obj.data.vertices]
    ys = [vertex.co.y for vertex in obj.data.vertices]
    return (max(xs) - min(xs), max(ys) - min(ys))


def make_slim_version(context, cfg, base, operator=None, with_lods=True):
    """Duplicate body armour, bake the slim skeleton, rebind it to the human rig.

    The copy keeps the original weights: the only differences are the slim shape
    baked from the slim skeleton and the hand vertices that now follow the forearm.
    Its LODs are built from the finished slim mesh, so the game finds _slim_lod1...
    """
    reporter = operator or _SilentOperator()
    if base is None or base.type != 'MESH':
        raise SlimError("Select the weight-painted body armour first")
    base_name, base_lod = strip_lod(base.name)
    if base_lod is not None:
        raise SlimError("Select the body armour itself, not one of its LODs")
    if is_slim_name(base.name):
        raise SlimError("%s is already a slim mesh" % base.name)
    if not base.vertex_groups:
        raise SlimError("%s has no weights - weight paint it first" % base.name)
    human = getattr(cfg, 'armature', None)
    if human is None or human.type != 'ARMATURE':
        human = bpy.data.objects.get(REFS_BODY_ARM)
    if human is None:
        raise SlimError("Set the human armature on the Weights tab first")
    slim_rig = find_slim_armature(cfg)
    if slim_rig is None:
        raise SlimError("Slim skeleton '%s' is missing - run Auto-detect so the reference "
                        "rigs are loaded" % SLIM_ARM_NAME)

    new_name = base_name + SLIM_SUFFIX
    saved = save_selection()
    try:
        force_object_mode()
        for old in slim_objects_for(base_name):
            mesh = old.data
            bpy.data.objects.remove(old, do_unlink=True)
            if mesh is not None and mesh.users == 0:
                bpy.data.meshes.remove(mesh)
        dup = base.copy()
        dup.data = base.data.copy()
        dup.name = new_name
        dup.data.name = new_name
        dup.animation_data_clear()
        if 'bl_exclude' in dup:
            del dup['bl_exclude']
        for modifier in list(dup.modifiers):
            if modifier.type == 'ARMATURE':
                dup.modifiers.remove(modifier)
        for collection in (list(base.users_collection) or [context.scene.collection]):
            collection.objects.link(dup)
        dup.parent = base.parent
        dup.parent_type = 'OBJECT'
        dup.matrix_world = base.matrix_world
        dup.hide_viewport = False
        try:
            dup.hide_set(False)
        except RuntimeError:
            pass
        size_before = _mesh_extents(dup)
        armature_mod = dup.modifiers.new(name="SlimArmature", type='ARMATURE')
        armature_mod.object = slim_rig
        armature_mod.use_vertex_groups = True
        armature_mod.use_bone_envelopes = False
        bpy.context.view_layer.update()
        select_only([dup], dup)
        with bpy.context.temp_override(**override_ctx(dup, [dup])):
            result = bpy.ops.object.convert(target='MESH')
        if 'FINISHED' not in result or dup.type != 'MESH':
            raise SlimError("Converting %s to mesh failed" % new_name)
        ensure_armature_modifier(dup, human)
        moved, removed_groups = move_hand_weights(dup)
        size_after = _mesh_extents(dup)
        shrank = any(after < before * 0.999
                     for after, before in zip(size_after, size_before) if before > 0.0)
        if not shrank:
            reporter.report({'WARNING'},
                            "%s is not narrower than %s - check that the slim skeleton "
                            "carries the slim shape" % (new_name, base.name))
        lod_made = 0
        if with_lods:
            make_lods(context, dup, cfg, reporter)
            lod_made = len([ob for ob in bpy.data.objects
                            if re.match(r'^%s_lod\d+' % re.escape(new_name), ob.name, re.I)])
        log("slim: %s v%d, hand v%d, groups removed %s, lod%d, size %s -> %s%s" % (
            new_name, len(dup.data.vertices), moved, removed_groups, lod_made,
            tuple(round(value, 3) for value in size_before),
            tuple(round(value, 3) for value in size_after),
            '' if shrank else ' NOT-SHRUNK'))
        return {'name': new_name, 'verts': len(dup.data.vertices), 'moved': moved,
                'removed_groups': removed_groups, 'lods': lod_made, 'shrunk': shrank,
                'object': dup}
    finally:
        restore_selection(saved)


def find_shader_group():
    for group in bpy.data.node_groups:
        if group.bl_idname == 'ShaderNodeTree' and (
                group.name == "BannerlordShader" or group.name.startswith("BannerlordShader.")):
            return group
    return None


def image_for(path, kind):
    img = bpy.data.images.load(path, check_existing=True)
    if kind in ('s', 'n'):
        try:
            img.colorspace_settings.name = 'Non-Color'
        except TypeError:
            pass
    else:
        try:
            img.colorspace_settings.name = 'sRGB'
        except TypeError:
            pass
    return img


def _fill_group_images(group, mat, tex):
    """Assign found textures to the image nodes inside a shader group copy."""
    assigned = set()
    for node in group.nodes:
        if node.bl_idname != 'ShaderNodeTexImage':
            continue
        kind = kind_from_node(node)
        if not kind or kind in assigned:
            continue
        img = image_for_mat(mat, kind, tex.get(kind))
        if img is None:
            continue
        node.image = img
        assigned.add(kind)
    return group


def build_group_material(mat, template, tex):
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    output = next((n for n in nodes if n.type == 'OUTPUT_MATERIAL'), None)
    if output is None:
        output = nodes.new('ShaderNodeOutputMaterial')
    group_name = "BannerlordShader_%s" % mat.name
    group = bpy.data.node_groups.get(group_name)
    if group is None or group == template:
        if group is not None and group != template:
            bpy.data.node_groups.remove(group)
        group = template.copy()
        group.name = group_name
    _fill_group_images(group, mat, tex)
    node = None
    for candidate in nodes:
        if candidate.type == 'GROUP' and candidate.node_tree == group:
            node = candidate
            break
    if node is None:
        for candidate in list(nodes):
            if candidate != output:
                nodes.remove(candidate)
        node = nodes.new('ShaderNodeGroup')
        node.node_tree = group
        node.location = (0, 0)
        shader_out = next((sock for sock in node.outputs if sock.type == 'SHADER'),
                          node.outputs[0] if node.outputs else None)
        if shader_out is not None:
            links.new(shader_out, output.inputs[0])
    else:
        node.location = (0, 0)
    return group


def build_preview_material(mat, tex):
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    for node in list(nodes):
        nodes.remove(node)
    output = nodes.new('ShaderNodeOutputMaterial')
    output.location = (600, 0)
    bsdf = nodes.new('ShaderNodeBsdfPrincipled')
    bsdf.location = (300, 0)
    links.new(bsdf.outputs[0], output.inputs[0])

    if tex.get('d'):
        node = nodes.new('ShaderNodeTexImage')
        node.image = image_for_mat(mat, 'd', tex['d'])
        node.location = (-400, 200)
        if node.image is not None:
            links.new(node.outputs['Color'], bsdf.inputs['Base Color'])
            if 'Alpha' in node.outputs and 'Alpha' in bsdf.inputs:
                links.new(node.outputs['Alpha'], bsdf.inputs['Alpha'])
    if tex.get('n'):
        tnode = nodes.new('ShaderNodeTexImage')
        tnode.image = image_for_mat(mat, 'n', tex['n'])
        tnode.location = (-400, -100)
        nmap = nodes.new('ShaderNodeNormalMap')
        nmap.location = (-100, -100)
        if tnode.image is not None:
            links.new(tnode.outputs['Color'], nmap.inputs['Color'])
            links.new(nmap.outputs['Normal'], bsdf.inputs['Normal'])
    if tex.get('s'):
        snode = nodes.new('ShaderNodeTexImage')
        snode.image = image_for_mat(mat, 's', tex['s'])
        snode.location = (-400, -400)
        sep_type = 'ShaderNodeSeparateColor' if hasattr(bpy.types, 'ShaderNodeSeparateColor') else 'ShaderNodeSeparateRGB'
        try:
            sep = nodes.new(sep_type)
        except RuntimeError:
            sep = nodes.new('ShaderNodeSeparateRGB')
        sep.location = (-100, -400)
        links.new(snode.outputs['Color'], sep.inputs[0])
        if 'Metallic' in bsdf.inputs:
            links.new(sep.outputs[0], bsdf.inputs['Metallic'])
        if 'Roughness' in bsdf.inputs:
            inv = nodes.new('ShaderNodeMath')
            inv.operation = 'SUBTRACT'
            inv.location = (100, -400)
            inv.inputs[0].default_value = 1.0
            links.new(sep.outputs[1], inv.inputs[1])
            links.new(inv.outputs[0], bsdf.inputs['Roughness'])
    return mat


def setup_viewport_material(mat, flags):
    if flags['alpha']:
        for attr, value in (('blend_method', 'CLIP'), ('shadow_method', 'CLIP'),
                            ('surface_render_method', 'DITHERED')):
            if hasattr(mat, attr):
                try:
                    setattr(mat, attr, value)
                except (TypeError, ValueError):
                    pass
    try:
        mat.use_backface_culling = False
    except AttributeError:
        pass


def apply_materials(context, objs, cfg, operator):
    template = find_shader_group()
    saved = save_selection()
    processed = set()
    tex_roots = []
    if cfg.texture_root:
        tex_roots.append(adir(cfg.texture_root))
    rows = []
    missing = []
    try:
        for obj in objs:
            for slot in obj.material_slots:
                mat = slot.material
                if mat is None or mat in processed:
                    continue
                processed.add(mat)
                tex = resolve_textures(mat, cfg)
                flags = material_flags(mat.name, cfg, tex)
                if template is not None:
                    build_group_material(mat, template, tex)
                else:
                    build_preview_material(mat, tex)
                setup_viewport_material(mat, flags)
                for kind in ('d', 's', 'n'):
                    if not tex.get(kind):
                        missing.append("%s: _%s" % (mat.name, kind))
                rows.append({
                    'material': mat.name,
                    'diffuse': os.path.basename(tex.get('d', '')) or '-',
                    'normal': os.path.basename(tex.get('n', '')) or '-',
                    'specular': os.path.basename(tex.get('s', '')) or '-',
                    'alpha': 'yes' if flags['alpha'] else 'no',
                    'two_sided': 'yes' if flags['two_sided'] else 'no',
                    'skinning': 'yes' if any(m.type == 'ARMATURE' for m in obj.modifiers) else 'no',
                })
    finally:
        restore_selection(saved)

    lines = ["material,diffuse,normal,specular,alpha,two_sided,skinning"]
    for row in rows:
        lines.append(",".join(row[k] for k in
                              ('material', 'diffuse', 'normal', 'specular', 'alpha', 'two_sided', 'skinning')))
    if cfg.export_root or cfg.mod_root or bpy.data.filepath:
        write_report_files(cfg, objs, "materials.csv", "\n".join(lines) + "\n")
    if missing:
        operator.report({'WARNING'}, "Materials done (%d), missing: %s" % (len(rows), ", ".join(missing[:5])))
    else:
        operator.report({'INFO'}, "Materials done: %d" % len(rows))
    return {'FINISHED'}


def collect_groups(objs):
    groups = {}
    for obj in objs:
        if obj.type != 'MESH':
            continue
        base, lod = strip_lod(obj.name)
        item = groups.setdefault(base, {'base': obj, 'lods': [], 'objects': []})
        if lod is not None:
            item['lods'].append((lod, obj))
        elif obj.name == base:
            item['base'] = obj
        item['objects'].append(obj)
    for item in groups.values():
        item['lods'].sort(key=lambda pair: pair[0])
        item['objects'].sort(key=lambda o: (strip_lod(o.name)[1] or 1, o.name))
    return groups


def object_visible(obj):
    """Viewport visibility, including hidden collections."""
    try:
        return bool(obj.visible_get())
    except Exception:
        return not obj.hide_viewport


def scene_projects(cfg, fallback="project"):
    """[(armour set name, [mesh objects])] grouped by mesh collection.

    Objects in a hidden collection or hidden individually are skipped, so a
    second unfinished set never affects the exported one.
    """
    projects = {}
    loose = []
    for obj in bpy.context.scene.objects:
        if obj.type != 'MESH' or not object_visible(obj):
            continue
        if excluded_object(obj, cfg) or not piece_slot(obj.name):
            continue
        name = safe_project_name(mesh_set_name(obj))
        if name != "project" or mesh_set_name(obj):
            projects.setdefault(name, []).append(obj)
        else:
            loose.append(obj)
    if loose:
        projects.setdefault(safe_project_name((cfg.project or "").strip() or fallback), []).extend(loose)
    return sorted(projects.items(), key=lambda item: item[0].lower())


def report_dirs(cfg, objs):
    """Folders of the armour sets the objects belong to (side reports)."""
    root = resolve_export_root(cfg)
    if not root:
        return []
    names = []
    for obj in objs:
        set_name = mesh_set_name(obj)
        name = safe_project_name(set_name) if set_name else safe_project_name(cfg.project or "project")
        if name not in names:
            names.append(name)
    if not names:
        names = [safe_project_name(cfg.project or "project")]
    return [ensure_dir(os.path.join(root, name)) for name in names]


def write_report_files(cfg, objs, filename, text):
    """Write a side report into every set folder touched by the objects."""
    written = []
    for folder in report_dirs(cfg, objs):
        path = os.path.join(folder, filename)
        try:
            write_text(path, text)
            written.append(path)
        except OSError as exc:
            log("cannot write %s: %s" % (path, exc))
    return written


def texture_roots(cfg):
    """Folders searched when a stored image path no longer exists."""
    roots = []
    for root in (adir(getattr(cfg, 'texture_root', '')), os.path.dirname(adir(bpy.data.filepath))):
        if root and root not in roots:
            roots.append(root)
    return roots


def resolve_textures_by_name(name, cfg, extra_roots=()):
    """Textures for a material name when only its name is known (validation)."""
    tex = {}
    roots = list(extra_roots) + texture_roots(cfg)
    for kind, img in images_by_name(name).items():
        path = image_file_path(img, roots)
        if path:
            tex[kind] = path
    for kind, path in find_textures_for(name, cfg.texture_root, tuple(roots)).items():
        tex.setdefault(kind, path)
    return tex


def resolve_textures(mat, cfg):
    """Textures for a material: named images, linked nodes, then the texture folder."""
    tex = resolve_textures_by_name(mat.name, cfg)
    for kind, img in image_nodes_from_material(mat).items():
        if kind in tex:
            continue
        path = image_file_path(img, texture_roots(cfg))
        if path:
            tex[kind] = path
    return tex


def apply_export_transforms(objects):
    """Apply Ctrl+A > All Transforms to source meshes, preserving shape keys."""
    force_object_mode()
    saved = save_selection()
    try:
        for obj in dict.fromkeys(objects):
            if obj.type != 'MESH':
                continue
            if obj.data.users > 1:
                obj.data = obj.data.copy()
            select_only([obj], obj)
            with bpy.context.temp_override(**override_ctx(obj, [obj])):
                result = bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
            if result != {'FINISHED'}:
                raise RuntimeError('Apply All Transforms failed: '+obj.name)
    finally:
        restore_selection(saved)


def export_fbx(filepath, objects, armature):
    hand_morphs = any(ob.type == 'MESH' and ob.data.shape_keys is not None
                      and len(ob.data.shape_keys.key_blocks) > 1 for ob in objects)
    kwargs = dict(
        filepath=filepath,
        use_selection=True,
        use_visible=False,
        use_active_collection=False,
        global_scale=1.0,
        apply_unit_scale=True,
        apply_scale_options='FBX_SCALE_NONE',
        use_space_transform=True,
        bake_space_transform=False,
        object_types={'ARMATURE', 'MESH'},
        use_mesh_modifiers=not hand_morphs,
        use_mesh_modifiers_render=True,
        mesh_smooth_type='FACE' if hand_morphs else 'OFF',
        colors_type='SRGB',
        use_subsurf=False,
        use_mesh_edges=False,
        use_tspace=hand_morphs,
        use_triangles=hand_morphs,
        use_custom_props=False,
        add_leaf_bones=False,
        primary_bone_axis='Y',
        secondary_bone_axis='X',
        armature_nodetype='NULL',
        bake_anim=not hand_morphs,
        bake_anim_use_all_bones=True,
        bake_anim_use_nla_strips=True,
        bake_anim_use_all_actions=True,
        bake_anim_force_startend_keying=True,
        bake_anim_step=1.0,
        bake_anim_simplify_factor=1.0,
        path_mode='AUTO',
        embed_textures=False,
        batch_mode='OFF',
        axis_forward='-Z',
        axis_up='Y',
        use_armature_deform_only=False,
    )
    kwargs = supported_kwargs(bpy.ops.export_scene.fbx, kwargs)
    selected = list(objects) + ([armature] if armature else [])
    saved = save_selection()
    try:
        select_only(selected, armature or objects[0])
        ensure_dir(os.path.dirname(filepath))
        with bpy.context.temp_override(**override_ctx(armature or objects[0], selected)):
            bpy.ops.export_scene.fbx(**kwargs)
    finally:
        restore_selection(saved)
    return filepath


def copy_textures_for_materials(materials, dest_dir, report):
    ensure_dir(dest_dir)
    copied = []
    for mat, tex in materials:
        for kind in ('d', 's', 'n'):
            src = tex.get(kind)
            if not src or not os.path.isfile(src):
                continue
            ext = os.path.splitext(src)[1].lower()
            target = os.path.join(dest_dir, "%s_%s%s" % (mat.name, kind, ext))
            if os.path.abspath(src) != os.path.abspath(target):
                shutil.copy2(src, target)
            copied.append(os.path.basename(target))
            if os.path.splitext(os.path.basename(src))[0].lower() != ("%s_%s" % (mat.name, kind)).lower():
                report.append("texture renamed: %s -> %s (editor needs the material name)" % (
                    os.path.basename(src), os.path.basename(target)))
    return copied


def editor_checklist(cfg, groups, material_rows, xml_info):
    lines = []
    lines.append("# Import checklist - %s" % (cfg.project or "project"))
    lines.append("")
    lines.append("Generated by Bannerlord Bridge %s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    lines.append("")
    lines.append("## 1. Modding Kit - Resource Browser")
    lines.append("")
    lines.append("Assets folder: `%s`" % (cfg.asset_folder or "<your project folder>"))
    lines.append("")
    lines.append("Fastest path (editor build 1.5.x has it): if this batch was exported into")
    lines.append("`<Mod>/AssetSources/<project>/`, open Resource Browser inside that mod and run")
    lines.append("`Scan new asset files` (context menu) once. Before the scan, the export creates")
    lines.append("named pbr_metallic materials, texture TPAC/RDC files and texture-slot GUID links.")
    lines.append("Verify the results against manifest.json. Export with the Editor closed.")
    lines.append("")
    lines.append("Manual path, if scanning does not pick the files up:")
    lines.append("1. Import the textures from the project folder (they are written next to the FBXs).")
    lines.append("2. Import each FBX from that same project folder (default import settings).")
    lines.append("3. Create / check materials using each `material` value in `manifest.json`.")
    lines.append("   Editor resolves the material by the original Blender/FBX material name; `editor_material` is only the submesh label shown in diagnostics.")
    lines.append("   Normal and Specular are picked up automatically when the file is named `<material>_n` / `<material>_s`.")
    lines.append("")
    lines.append("## 2. Material flags")
    lines.append("")
    lines.append("| material | alpha | two sided | skinning | do_not_use_alpha |")
    lines.append("|---|---|---|---|---|")
    for row in material_rows:
        if row['alpha'] == 'yes':
            flag = "UNCHECK (%s)" % (row.get('alpha_source') or "name")
        else:
            flag = "check"
        lines.append("| %s | %s | %s | %s | %s |" % (
            row['material'], row['alpha'], row['two_sided'], row['skinning'], flag))
    lines.append("")
    lines.append("## 3. Pieces in this batch")
    lines.append("")
    lines.append("| piece | verts | LODs | FBX |")
    lines.append("|---|---|---|---|")
    for name, info in sorted(groups.items()):
        lines.append("| %s | %d | %d | %s |" % (
            name, len(info['base'].data.vertices) if info['base'] else 0,
            len(info['lods']), os.path.basename(info.get('fbx', '-'))))
    lines.append("")
    if xml_info.get('missing'):
        lines.append("## 4. XML")
        lines.append("")
        lines.append("These meshes are not referenced by any `mesh=\"...\"` in `%s`:" % (cfg.module_data or "ModuleData"))
        for name in xml_info['missing']:
            lines.append("- `%s`" % name)
        lines.append("")
    lines.append("## 5. Reminders")
    lines.append("")
    lines.append("- Armature must be selected together with the meshes (already done by the exporter).")
    lines.append("- Add Leaf Bones must stay OFF (already done).")
    lines.append("- Diffuse texture is required. Normal/specular are optional; the Editor assigns matching `_n` / `_s` maps when present.")
    lines.append("- Uniform scale 1.0, units metres.")
    lines.append("")
    return "\n".join(lines)


def scan_module_xml(module_data):
    names = set()
    files = []
    if not module_data or not os.path.isdir(module_data):
        return names, files
    rx = re.compile(r'mesh\s*=\s*"([^"]+)"', re.IGNORECASE)
    for root, _dirs, filenames in os.walk(module_data):
        for fname in filenames:
            if not fname.lower().endswith('.xml'):
                continue
            path = os.path.join(root, fname)
            try:
                with open(path, 'r', encoding='utf-8', errors='ignore') as fh:
                    text = fh.read()
            except OSError:
                continue
            found = rx.findall(text)
            if found:
                files.append(path)
            names.update(n.strip().lower() for n in found)
    return names, files


def clone_item_xml(template_path, template_id, new_id, mesh_name, display_name):
    with open(template_path, 'r', encoding='utf-8', errors='ignore') as fh:
        return clone_item_xml_text(fh.read(), template_id, new_id, mesh_name, display_name)


def clone_item_xml_text(text, template_id, new_id, mesh_name, display_name):
    pattern = re.compile(r'<Item\b[^>]*\bid\s*=\s*"%s"[^>]*>.*?</Item>' % re.escape(template_id), re.S)
    match = pattern.search(text)
    if not match:
        return None
    block = match.group(0)
    block = re.sub(r'\bid\s*=\s*"%s"' % re.escape(template_id), 'id="%s"' % new_id, block, count=1)
    block = re.sub(r'\bmesh\s*=\s*"[^"]*"', 'mesh="%s"' % mesh_name, block, count=1)
    if display_name:
        safe = (display_name.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))
        block = re.sub(r'\bname\s*=\s*"\{=[^}]*\}[^"]*"', 'name="{=!}%s"' % safe, block, count=1)
        block = re.sub(r'\bname\s*=\s*"[^"]*"', 'name="{=!}%s"' % safe, block, count=1)
    return block


BUILTIN_ITEM_TEMPLATES = """<!-- Templates for Bannerlord Bridge: set this file as "Template XML" in the Project tab
     and use these ids as the five template item ids. The add-on clones the matching
     <Item> block for every exported mesh, replaces id/mesh/name and writes the result
     into ModuleData/items.xml. Nothing in the game is overridden. -->
<Items>
	<Item
		id="template_body"
		name="Template Body"
		mesh="template_body"
		culture="Culture.empire"
		weight="12"
		difficulty="0"
		appearance="1"
		Type="BodyArmor">
		<ItemComponent>
			<Armor
				body_armor="40"
				leg_armor="18"
				arm_armor="12"
				covers_body="true"
				modifier_group="plate"
				material_type="Plate" />
		</ItemComponent>
		<Flags Civilian="false" />
	</Item>

	<Item
		id="template_boots"
		name="Template Boots"
		mesh="template_boots"
		culture="Culture.empire"
		weight="3"
		difficulty="0"
		appearance="1"
		Type="LegArmor">
		<ItemComponent>
			<Armor
				leg_armor="20"
				covers_legs="true"
				modifier_group="plate"
				material_type="Plate" />
		</ItemComponent>
		<Flags Civilian="false" />
	</Item>

	<Item
		id="template_gloves"
		name="Template Gloves"
		mesh="template_gloves"
		culture="Culture.empire"
		weight="1"
		difficulty="0"
		appearance="1"
		Type="HandArmor">
		<ItemComponent>
			<Armor
				arm_armor="12"
				covers_hands="true"
				modifier_group="plate"
				material_type="Plate" />
		</ItemComponent>
		<Flags Civilian="false" />
	</Item>

	<Item
		id="template_helmet"
		name="Template Helmet"
		mesh="template_helmet"
		culture="Culture.empire"
		weight="2"
		difficulty="0"
		appearance="1"
		Type="HeadArmor">
		<ItemComponent>
			<Armor
				head_armor="30"
				hair_cover_type="all"
				modifier_group="plate"
				material_type="Plate" />
		</ItemComponent>
		<Flags Civilian="false" />
	</Item>

	<Item
		id="template_shoulder"
		name="Template Shoulder"
		mesh="template_shoulder"
		culture="Culture.empire"
		weight="4"
		difficulty="0"
		appearance="1"
		Type="Cape">
		<ItemComponent>
			<Armor
				body_armor="10"
				modifier_group="plate"
				material_type="Plate" />
		</ItemComponent>
		<Flags Civilian="false" />
	</Item>
</Items>
"""

DEFAULT_TEMPLATE_IDS = {
    'body': 'template_body', 'boots': 'template_boots', 'gloves': 'template_gloves',
    'helmet': 'template_helmet', 'shoulder': 'template_shoulder',
}


def bundled_template_path():
    """The item template file that ships with the add-on (no manual setup needed)."""
    name = 'bannerlord_item_templates.xml'
    candidates = [os.path.dirname(os.path.abspath(__file__))]
    try:
        candidates.extend(helper_search_paths(bpy.context.scene.blcfg))
    except Exception:
        pass
    for folder in candidates:
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    return ""


def item_template_file(cfg):
    """User template when set, otherwise the bundled one (last resort: embedded)."""
    configured = adir(getattr(cfg, 'template_xml', '') or '')
    if configured and os.path.isfile(configured):
        return configured
    return bundled_template_path()


def item_template_text(cfg):
    """Template XML text: user file, then shipped file, then the text inside this .py."""
    path = item_template_file(cfg)
    if path:
        with open(path, 'r', encoding='utf-8', errors='ignore') as handle:
            return handle.read(), path
    return BUILTIN_ITEM_TEMPLATES, 'embedded in the add-on' 


def write_item_xml(module_data, snippets):
    """Merge generated <Item> blocks into ModuleData/items.xml and keep it valid XML.

    The file is rebuilt from parsed elements: a template that ends with <Items/>
    or a previously broken file must never leave items outside the root element.
    """
    folder = adir(module_data)
    if not folder or not snippets:
        return ""
    import xml.etree.ElementTree as ET
    target = os.path.join(folder, 'items.xml')
    if os.path.isfile(target):
        shutil.copy2(target, target + '.bak')
    existing = []
    if os.path.isfile(target):
        try:
            existing = list(ET.parse(target).getroot().findall('Item'))
        except ET.ParseError as exc:
            log("items.xml was not valid XML (%s); rebuilding it" % exc)
    generated = []
    for snippet in snippets:
        try:
            wrapper = ET.fromstring('<Items>' + snippet + '</Items>')
            generated.extend(list(wrapper))
        except ET.ParseError as exc:
            log("cannot parse a generated item block: %s" % exc)
    if not generated:
        return ""
    fresh_ids = {element.get('id') for element in generated}
    root = ET.Element('Items')
    for element in existing:
        if element.get('id') not in fresh_ids:
            root.append(element)
    for element in generated:
        root.append(element)
    ET.indent(root, space='\t')
    payload = b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding='utf-8')
    with open(target, 'wb') as handle:
        handle.write(payload)
    try:
        ET.fromstring(payload)
    except ET.ParseError as exc:
        log("written items.xml is invalid: %s" % exc)
        return ""
    return ", ".join(element.get('id') or "?" for element in generated)


def xml_snippets(cfg, groups):
    snippets = []
    template_map = {
        'body': cfg.tpl_body or DEFAULT_TEMPLATE_IDS['body'],
        'boots': cfg.tpl_boots or DEFAULT_TEMPLATE_IDS['boots'],
        'gloves': cfg.tpl_gloves or DEFAULT_TEMPLATE_IDS['gloves'],
        'helmet': cfg.tpl_helmet or DEFAULT_TEMPLATE_IDS['helmet'],
        'shoulder': cfg.tpl_shoulder or DEFAULT_TEMPLATE_IDS['shoulder'],
    }
    template_text, template_file = item_template_text(cfg)
    notes = []
    for name in sorted(groups):
        if is_slim_name(name):
            # The game picks <mesh>_slim up automatically; an item entry would duplicate it.
            continue
        slot = piece_slot(name)
        tpl = template_map.get(slot or '')
        if not tpl:
            notes.append("%s: no template item id for slot '%s'" % (name, slot or '?'))
            continue
        custom = (getattr(cfg, "item_name_" + (slot or ""), "") or "").strip()
        display = custom or name.replace('_', ' ').title()
        block = clone_item_xml_text(template_text, tpl, name, name, display)
        entry = groups.get(name) or {}
        if block and slot == 'gloves':
            is_bracer, ratio = bracer_info(entry.get('base'))
            if is_bracer:
                block = re.sub(r'covers_hands\s*=\s*"[^"]*"', 'covers_hands="false"', block)
                notes.append("%s: bracer, hands stay visible" % name)
        if block:
            snippets.append(block)
        else:
            notes.append("%s: template item '%s' not found in %s" % (name, tpl, template_file))
    return snippets, notes


def resolve_export_root(cfg):
    """Export root: explicit setting, else <Mod>/AssetSources, else folder of the .blend."""
    root = adir(cfg.export_root)
    if root:
        return root
    mod = adir(cfg.mod_root)
    if mod:
        return os.path.join(mod, "AssetSources")
    blend = adir(bpy.data.filepath)
    if blend:
        return os.path.dirname(blend)
    return ""


def editor_launcher_running():
    """True when a Bannerlord launcher process is already running."""
    try:
        return plat.process_running()
    except Exception as exc:
        log("launcher detection failed: %s" % exc)
        return False


_GAME_ROOT_CACHE = []


def _root_above(path):
    """Climb from any path inside the install until the folder that owns bin/."""
    current = adir(path)
    while current:
        if (os.path.isdir(os.path.join(current, "bin", "Win64_Shipping_Client"))
                or os.path.isdir(os.path.join(current, "Modules", "Native"))):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return ""


def find_installed_game_root():
    """Locate the install through the platform layer (Steam on every system)."""
    if _GAME_ROOT_CACHE:
        return _GAME_ROOT_CACHE[0]
    found = plat.find_game_install()
    if found:
        _GAME_ROOT_CACHE.append(found)
    return found


def game_root_from_config(cfg):
    """Install folder from any configured path, else from the Steam installation."""
    for field in ("kit_root", "mod_root", "export_root", "module_data"):
        found = _root_above(getattr(cfg, field, ""))
        if found:
            return found
    return find_installed_game_root()


def launcher_path(cfg, editor=False):
    """Launcher binary of the game or the Editor build (Windows only)."""
    return plat.launcher_executable(game_root_from_config(cfg), editor=editor)


STEAM_APP_GAME = "261550"
STEAM_APP_KIT = "1393600"


def launch_via_steam(app_id):
    """Ask Steam to start the app; Steam shows the launcher popup."""
    opened = plat.open_url("steam://rungameid/%s" % app_id)
    if not opened:
        log("steam://rungameid/%s could not be opened" % app_id)
    return opened


def launch_launcher(cfg, editor=False):
    """Open the game launcher (261550) or the Modding Kit (1393600) through Steam."""
    if launch_via_steam(STEAM_APP_KIT if editor else STEAM_APP_GAME):
        if editor:
            return True, "Steam is opening the Modding Kit"
        return True, "Steam is opening the Bannerlord launcher - tick the module, then Play"
    path = launcher_path(cfg, editor=editor)
    if path:
        try:
            subprocess.Popen([path], cwd=os.path.dirname(path))
            if editor:
                return True, "Modding Kit launcher opened - choose Edit Mode"
            return True, "Launcher opened - tick the module, then press Play"
        except OSError as exc:
            return False, "Could not start the Launcher: %s" % exc
    if not plat.WINDOWS:
        return False, ("Steam could not start the app. Start Steam and launch Mount & Blade II "
                       "from your library, or set the game folder in the Project tab.")
    return False, ("Bannerlord install folder not found. Set 'Modding Kit' in the Project tab "
                   "or install the game through Steam.")


def launch_editor(cfg):
    """Start the Modding Kit launcher; entering Edit Mode remains user-controlled."""
    return launch_launcher(cfg, editor=True)


def launch_game(cfg):
    """Open the normal game launcher (module list), not the game itself."""
    return launch_launcher(cfg, editor=False)


def set_export_progress(cfg, value, text):
    """Update the panel progress bar and Blender's native progress indicator."""
    cfg.export_progress = max(0.0, min(1.0, float(value)))
    cfg.export_status = text
    try:
        window_manager = bpy.context.window_manager
        if window_manager is not None:
            window_manager.progress_update(int(cfg.export_progress * 100))
    except Exception:
        pass
    try:
        bpy.ops.wm.redraw_timer(type='DRAW_WIN_SWAP', iterations=1)
    except Exception:
        pass


def handoff_preflight(context, cfg):
    """Non-destructive handoff checks; preserves the model's existing bone weights."""
    objs = [ob for ob in list_meshes(visible_only=True) if not excluded_object(ob, cfg)]
    failures = []
    for obj in sorted(objs, key=lambda ob: ob.name.lower()):
        stats = vertex_stats(obj)
        if stats['unweighted']:
            failures.append("%s: %d unweighted vertices" % (obj.name, stats['unweighted']))
    return failures


def _tpac_xxh64(data, seed=0):
    p1,p2,p3,p4,p5=(11400714785074694791,14029467366897019727,1609587929392839161,9650029242287828579,2870177450012600261); m=0xffffffffffffffff
    rot=lambda x,r:((x<<r)|(x>>(64-r)))&m
    rnd=lambda a,v:(rot((a+v*p2)&m,31)*p1)&m
    n=len(data); i=0
    if n>=32:
        v=[(seed+p1+p2)&m,(seed+p2)&m,seed&m,(seed-p1)&m]
        while i+32<=n:
            for k in range(4): v[k]=rnd(v[k],struct.unpack_from('<Q',data,i+8*k)[0])
            i+=32
        h=(rot(v[0],1)+rot(v[1],7)+rot(v[2],12)+rot(v[3],18))&m
        for x in v: h=((h^rnd(0,x))*p1+p4)&m
    else: h=(seed+p5)&m
    h=(h+n)&m
    while i+8<=n: h=(rot(h^rnd(0,struct.unpack_from('<Q',data,i)[0]),27)*p1+p4)&m; i+=8
    if i+4<=n: h=(rot(h^((struct.unpack_from('<I',data,i)[0]*p1)&m),23)*p2+p3)&m; i+=4
    while i<n: h=(rot(h^((data[i]*p5)&m),11)*p1)&m; i+=1
    h^=h>>33; h=(h*p2)&m; h^=h>>29; h=(h*p3)&m; h^=h>>32
    return h


def _native_pbr_template(mod_root):
    """Read a Native layout, but explicitly use the requested pbr_metallic shader."""
    sdk = _tpac_sdk_for_module(mod_root, 'project')
    native=os.path.join(os.path.dirname(mod_root),'Native','AssetPackages','materials.tpac')
    data=open(native,'rb').read()
    marker=struct.pack('<i',len(b'armor_roman_padded_leather_shirt_itm'))+b'armor_roman_padded_leather_shirt_itm'
    at=data.find(marker)
    if at<0: raise RuntimeError('Native material template not found')
    record,_=sdk.parse_mtl(data,at+len(marker))
    record['shader'] = sdk.find_shader('pbr_metallic')
    record['sflags'] = list(record['sflags'])
    if 'disable_vertex_color_alpha' not in record['sflags']:
        record['sflags'].append('disable_vertex_color_alpha')
    record['vlayout'] = list(record['vlayout'])
    if 'skinning' not in record['vlayout']:
        record['vlayout'].append('skinning')
    return sdk.pack_mtl(record)


def _write_pbr_tpac(assets, name, record):
    """Write one pbr_metallic resource; filename and serialized key must match."""
    mtype=bytes.fromhex('9313b01d0269194f83bab37a39830717')
    encoded=name.encode('ascii'); path=os.path.join(assets,name+'.tpac')
    old=open(path,'rb').read(0x44) if os.path.isfile(path) else None
    package=old[0x08:0x18] if old else uuid.uuid4().bytes
    resource=old[0x34:0x44] if old and len(old)>=0x44 else uuid.uuid4().bytes
    body=bytearray(b'TPAC'+struct.pack('<I',2)+package+struct.pack('<I',1)+bytes(8)+mtype+resource+bytes(4)+struct.pack('<i',len(encoded))+encoded+record)
    struct.pack_into('<I',body,0x1c,len(body)-0x24)
    with open(path,'wb') as output: output.write(body)


def create_material_placeholders(cfg, objects=None):
    """Create material resources *before* the first FBX/image handoff.

    Their first version uses safe Native PBR texture references.  This gives the
    Editor every material key while it imports geometry.  After the Editor has
    assigned GUIDs to this model's textures, the next Export replaces those
    references with the imported texture GUIDs.
    """
    mod_root=adir(cfg.mod_root); project=(cfg.project or 'project').strip()
    if not mod_root or not os.path.isfile(os.path.join(mod_root, 'SubModule.xml')): return 0
    assets=os.path.join(mod_root,'Assets',project); os.makedirs(assets,exist_ok=True)
    template=bytearray(_native_pbr_template(mod_root)); made=0; names=set()
    if objects is None:
        objects = [ob for ob in list_meshes(visible_only=True) if not excluded_object(ob, cfg)]
    for obj in objects:
        if excluded_object(obj, cfg):
            continue
        for slot in obj.material_slots:
            if slot.material is not None: names.add(slot.material.name)
    for name in sorted(names):
        try: name.encode('ascii')
        except UnicodeEncodeError: log('Material TPAC skipped (non-ASCII name): '+name); continue
        path=os.path.join(assets,name+'.tpac')
        if not os.path.isfile(path):
            record=bytearray(template)
            struct.pack_into('<Q',record,len(record)-16,_tpac_xxh64(record[:-16]))
            _write_pbr_tpac(assets,name,record); made+=1
    return made


def build_imported_pbr_materials(cfg):
    """Create opaque material TPACs after Resource Browser has made texture TPACs.

    The first Export to Modding Kit writes source images.  Resource Browser must
    import them first because only it assigns their TPAC GUIDs.  A second press
    of the *same* export button then writes the material resources.
    """
    mod_root=adir(cfg.mod_root); project=(cfg.project or 'project').strip()
    source=os.path.join(mod_root,'AssetSources',project); assets=os.path.join(mod_root,'Assets',project)
    manifest_path=os.path.join(source,'manifest.json'); tex_dir=os.path.join(assets,'textures')
    if not os.path.isfile(manifest_path) or not os.path.isdir(tex_dir): return 0, 'Texture TPACs are not imported yet'
    manifest=json.load(open(manifest_path,encoding='utf-8')); rows=[]
    for piece in manifest.get('pieces',[]): rows.extend(piece.get('materials',[]))
    template=_native_pbr_template(mod_root); mtype=bytes.fromhex('9313b01d0269194f83bab37a39830717')
    old={0:bytes.fromhex('6c73ca8c3eae1f4c9d035923e7015daf'),2:bytes.fromhex('853cee89459a3d47ab1c4b759a076990'),4:bytes.fromhex('124baf9b5eece342a5841f523d32f6ad')}
    made=0; waiting=[]
    for row in rows:
        if row.get('flags',{}).get('alpha') or row.get('flags',{}).get('two_sided'): continue
        textures=row.get('textures',{});
        if not all(textures.get(k) for k in ('d','n','s')): continue
        paths={slot:os.path.join(tex_dir,os.path.splitext(textures[key])[0]+'_tex.tpac') for slot,key in ((0,'d'),(2,'n'),(4,'s'))}
        source_paths=[os.path.join(source,textures[k]) for k in ('d','n','s')]
        if any(not os.path.isfile(p) for p in paths.values()) or any(os.path.getmtime(paths[s]) < os.path.getmtime(src) for s,src in zip((0,2,4),source_paths)):
            waiting.append(row.get('material','material')); continue
        resolved={slot:open(path,'rb').read()[0x34:0x44] for slot,path in paths.items()}
        if any(len(g)!=16 for g in resolved.values()): raise RuntimeError('Invalid imported texture TPAC')
        rec=bytearray(template)
        for slot,needle in old.items():
            at=rec.find(needle)
            if at<0: raise RuntimeError('PBR template texture slot is invalid')
            rec[at:at+16]=resolved[slot]
        struct.pack_into('<Q',rec,len(rec)-16,_tpac_xxh64(rec[:-16]))
        name=row['material']; encoded=name.encode('ascii'); package=uuid.uuid4().bytes; resource=uuid.uuid4().bytes
        body=bytearray(b'TPAC'+struct.pack('<I',2)+package+struct.pack('<I',1)+bytes(8)+mtype+resource+bytes(4)+struct.pack('<i',len(encoded))+encoded+rec)
        struct.pack_into('<I',body,0x1c,len(body)-0x24)
        open(os.path.join(assets,name+'.tpac'),'wb').write(body); made+=1
    if made: return made, 'Material TPAC created — Scan New Asset Files once more'
    if waiting: return 0, 'Import current textures first: Scan New Asset Files, then press Export to Modding Kit again'
    return 0, 'No supported opaque materials need creation'


HELPER_MODULES = ('bannerlord_tpac_config', 'bannerlord_tpac_sdk', 'bannerlord_blender_mesh',
                  'bannerlord_mesh_writer', 'bannerlord_tw_formats', 'bannerlord_pngio')


def helper_search_paths(cfg=None):
    """Folders that may contain the bannerlord_* helper modules (direct export)."""
    candidates = [os.path.dirname(os.path.abspath(__file__))]
    if cfg is not None:
        configured = bpy.path.abspath(getattr(cfg, "helper_folder", "") or "")
        if configured:
            candidates.append(configured)
    if bpy.data.filepath:
        candidates.append(os.path.dirname(bpy.data.filepath))
    unique = []
    for folder in candidates:
        if folder and folder not in unique:
            unique.append(folder)
    return unique


def find_helper_folder(cfg=None):
    """First folder that really contains the helper modules, else None."""
    for folder in helper_search_paths(cfg):
        if all(os.path.isfile(os.path.join(folder, name + ".py")) for name in HELPER_MODULES):
            return folder
    return None


def ensure_helper_modules(cfg=None):
    """Insert the helper folders into sys.path; return (ok, folder_or_error)."""
    folder = find_helper_folder(cfg)
    for candidate in reversed(helper_search_paths(cfg)):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)
    if folder is None:
        return False, ("Direct export needs the bannerlord_* helper modules. "
                       "Put them next to the add-on or set 'Helper modules folder' in the Project tab.")
    return True, folder


def _tpac_sdk_for_module(mod_root, project):
    """Load the bundled, version-pinned TPAC writer for this module.

    The writer is deliberately invoked only after Blender has copied the source
    PNG files.  It creates exactly the same loose Assets/ and RuntimeDataCache/
    resources that the Modding Kit importer would create, so the subsequent
    Resource Browser scan only needs to discover FBX and refresh its index.
    """
    ok, folder = ensure_helper_modules(bpy.context.scene.blcfg if bpy.context.scene else None)
    if not ok:
        raise RuntimeError(folder)
    game_root = os.path.dirname(os.path.dirname(mod_root))
    os.environ['BANNERLORD_DIR'] = game_root
    os.environ['BANNERLORD_MODULE_DIR'] = mod_root
    os.environ['MODULE_ASSET_SUB'] = project
    import bannerlord_tpac_config
    import bannerlord_tpac_sdk
    importlib.reload(bannerlord_tpac_config)
    return importlib.reload(bannerlord_tpac_sdk)


def _write_placeholder_texture(source, material, kind, rgba):
    """Neutral stand-in image for a missing diffuse/normal/specular map."""
    import numpy as np
    import bannerlord_pngio as pngio
    path = os.path.join(source, '%s_%s.png' % (material, kind))
    img = np.zeros((8, 8, 4), dtype=np.uint8)
    img[:, :, :] = rgba
    pngio.write_png(path, img)
    return path


ALPHA_BLEND_MODE = 'factor'
ALPHA_TEST_REF = 0.2
ALPHA_SHADER_FLAGS = ['alpha_test', 'use_specular', 'disable_vertex_color_alpha']


def apply_alpha_material_profile(record, two_sided=True):
    """Cutout settings from the Editor material panel for alpha materials.

    Alpha Blend Mode 'factor', Alpha Test 20, Two Sided on, alpha_test /
    use_specular / disable_vertex_color_alpha on and every other shader flag off.
    """
    record['blend'] = ALPHA_BLEND_MODE
    record['alpha_ref'] = ALPHA_TEST_REF
    record['sflags'] = list(ALPHA_SHADER_FLAGS)
    record['mflags'] = ['two_sided'] if two_sided else []
    return record


def create_ready_texture_and_material_tpac(cfg):
    """Make PNG-backed texture TPAC/RDCs and bind PBR material slots by GUID.

    Returns (texture_count, material_count, note).  This runs behind the one
    Blender export button; GUIDs are new per texture resource and are inserted
    into material slots 0/2/4 before the user performs the single Editor scan.
    """
    mod_root=adir(cfg.mod_root); project=(cfg.project or 'project').strip()
    source=os.path.join(mod_root,'AssetSources',project)
    manifest_path=os.path.join(source,'manifest.json')
    if not os.path.isfile(manifest_path):
        return 0,0,'Manifest was not written; TPAC generation skipped'
    manifest=json.load(open(manifest_path,encoding='utf-8')); rows=[]
    for piece in manifest.get('pieces',[]): rows.extend(piece.get('materials',[]))
    by_name={row.get('material'):row for row in rows if row.get('material')}
    try:
        sdk=_tpac_sdk_for_module(mod_root, project)
    except Exception as exc:
        return 0,0,'TPAC writer unavailable: %s' % exc
    texture_guids={}; texture_count=0
    for row in by_name.values():
        for kind in ('d','n','s'):
            filename=row.get('textures',{}).get(kind)
            if not filename: continue
            png=os.path.join(source,filename)
            if not os.path.isfile(png): continue
            tex_name=os.path.splitext(filename)[0]
            try:
                _out,_rdc,info=sdk.write_texture(png, name=tex_name,
                    fmt='rgba8', mips=False,
                    usage={'d':'albedo','n':'normalmap','s':'specularmap'}[kind],
                    force=True, out_dir=os.path.join(mod_root,'Assets',project),
                    rdc_dir=os.path.join(mod_root,'RuntimeDataCache'))
                texture_guids[tex_name]=info['resource']; texture_count+=1
            except Exception as exc:
                return texture_count,0,'Texture TPAC failed for %s: %s' % (filename,exc)
    template=_native_pbr_template(mod_root)
    assets=os.path.join(mod_root,'Assets',project); material_count=0
    alpha_applied=[]; sided_only=[]; placeholders=[]
    alpha_enabled = bool(getattr(cfg, 'alpha_material_flags', True))
    for name,row in sorted(by_name.items()):
        flags=row.get('flags',{})
        guids={slot:texture_guids.get(os.path.splitext(row.get('textures',{}).get(kind,''))[0])
               for slot,kind in ((0,'d'),(2,'n'),(4,'s'))}
        try: name.encode('ascii')
        except UnicodeEncodeError: return texture_count,material_count,'Non-ASCII material name: '+name
        for kind,slot,pixel in (('d',0,(128,128,128,255)), ('n',2,(128,128,255,255)), ('s',4,(32,32,32,255))):
            if guids.get(slot): continue
            try:
                png=_write_placeholder_texture(source,name,kind,pixel)
                tex_name=os.path.splitext(os.path.basename(png))[0]
                _out,_rdc,info=sdk.write_texture(png, name=tex_name, fmt='rgba8', mips=False,
                    usage={'d':'albedo','n':'normalmap','s':'specularmap'}[kind],
                    force=True, out_dir=os.path.join(mod_root,'Assets',project),
                    rdc_dir=os.path.join(mod_root,'RuntimeDataCache'))
                guids[slot]=info['resource']; texture_guids[tex_name]=info['resource']; texture_count+=1
                placeholders.append('%s_%s' % (name,kind))
                log('placeholder texture added for %s_%s (no source image)' % (name,kind))
            except Exception as exc:
                return texture_count,material_count,'Texture placeholder failed for %s_%s: %s' % (name,kind,exc)
        if not guids.get(0):
            return texture_count,material_count,'Missing diffuse GUID for '+name
        record,_ = sdk.parse_mtl(template,0)
        record['tex'] = [(slot,guids.get(slot) or bytes(16)) for slot in (0,2,4)]
        if flags.get('alpha') and alpha_enabled:
            apply_alpha_material_profile(record)
            alpha_applied.append(name)
        elif flags.get('two_sided'):
            record['mflags'] = list(record['mflags'])
            if 'two_sided' not in record['mflags']:
                record['mflags'].append('two_sided')
            sided_only.append(name)
        rec=sdk.pack_mtl(record)
        _write_pbr_tpac(assets,name,rec); material_count+=1
    suffix=''
    if alpha_applied:
        suffix += '; alpha cutout flags applied: ' + ', '.join(sorted(alpha_applied))
    if sided_only:
        suffix += '; two sided flag set: ' + ', '.join(sorted(sided_only))
    if placeholders:
        suffix += ('; PLACEHOLDER textures used: ' + ', '.join(sorted(set(placeholders))))
    return texture_count,material_count,'Texture TPAC/RDC and PBR material GUID links are ready'+suffix

def ensure_editor_asset_folders(cfg):
    """Prepare the selected module for one-click Resource Browser handoff."""
    mod_root = adir(cfg.mod_root)
    if not mod_root:
        return False, "Choose Mod Root first"
    if not os.path.isfile(os.path.join(mod_root, 'SubModule.xml')):
        return False, "Mod Root must contain SubModule.xml"
    project = (cfg.project or 'project').strip()
    if not re.match(r'^[A-Za-z0-9_.-]+$', project):
        return False, "Project: use letters, digits, dot, dash or underscore"
    try:
        for base in ('AssetSources', 'Assets', 'EmAssetPackages'):
            os.makedirs(os.path.join(mod_root, base, project), exist_ok=True)
    except OSError as exc:
        return False, "Could not prepare asset folders: %s" % exc
    cfg.asset_folder = project
    cfg.export_root = os.path.join(mod_root, 'AssetSources')
    return True, project


def export_state_path(cfg):
    root = resolve_export_root(cfg)
    if not root:
        return ""
    return os.path.join(root, cfg.project or "project", "export_state.json")


def load_export_state(cfg):
    path = export_state_path(cfg)
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("pieces"), dict):
                return data
        except Exception as exc:
            log("export state unreadable (%s); a full export will run" % exc)
    return {"version": 1, "pieces": {}}


def save_export_state(cfg, state):
    path = export_state_path(cfg)
    if not path:
        return
    try:
        ensure_dir(os.path.dirname(path))
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=1, ensure_ascii=False)
        os.replace(temp, path)
    except OSError as exc:
        log("cannot write export state: %s" % exc)


def piece_signature(group, cfg, armature):
    """Hash of everything that changes the generated geometry for one piece."""
    import hashlib
    import numpy as np

    digest = hashlib.sha1()
    digest.update(b"bannerlord-bridge-piece-v2")
    digest.update(("%.6f" % bpy.context.scene.unit_settings.scale_length).encode())
    if armature is not None:
        digest.update(np.asarray(armature.matrix_world, dtype=np.float64).tobytes())
    for obj in group["objects"]:
        mesh = obj.data
        digest.update(obj.name.encode("utf-8"))
        digest.update(np.asarray(obj.matrix_world, dtype=np.float64).tobytes())
        counts = np.asarray([len(mesh.vertices), len(mesh.loops), len(mesh.polygons)], dtype=np.int64)
        digest.update(counts.tobytes())
        coords = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
        mesh.vertices.foreach_get("co", coords)
        digest.update(coords.tobytes())
        loop_index = np.empty(len(mesh.loops), dtype=np.int32)
        mesh.loops.foreach_get("vertex_index", loop_index)
        digest.update(loop_index.tobytes())
        material_index = np.empty(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get("material_index", material_index)
        digest.update(material_index.tobytes())
        for layer in list(mesh.uv_layers)[:2]:
            uv = np.empty(len(mesh.loops) * 2, dtype=np.float32)
            layer.data.foreach_get("uv", uv)
            digest.update(uv.tobytes())
        digest.update(",".join(slot.material.name if slot.material else ""
                               for slot in obj.material_slots).encode("utf-8"))
        keys = mesh.shape_keys
        if keys:
            digest.update(",".join(block.name for block in keys.key_blocks).encode("utf-8"))
            for block in keys.key_blocks:
                frame = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
                block.data.foreach_get("co", frame)
                digest.update(frame.tobytes())
        digest.update(str(len(obj.vertex_groups)).encode())
        for vertex in mesh.vertices:
            for element in vertex.groups:
                digest.update(np.asarray([vertex.index, element.group, round(element.weight, 5)],
                                         dtype=np.float64).tobytes())
        digest.update(",".join("%s:%s" % (mod.type, getattr(mod, "object", None).name
                                          if getattr(mod, "object", None) else "")
                               for mod in obj.modifiers).encode("utf-8"))
    materials = sorted({slot.material.name for obj in group["objects"]
                        for slot in obj.material_slots if slot.material})
    for name in materials:
        digest.update(name.encode("utf-8"))
        material = bpy.data.materials.get(name)
        if material is None:
            continue
        for kind, path in sorted(resolve_textures(material, cfg).items()):
            try:
                stat = os.stat(path)
                digest.update(("%s:%d:%d" % (path, stat.st_size, int(stat.st_mtime))).encode("utf-8"))
            except OSError:
                digest.update(path.encode("utf-8"))
    return digest.hexdigest()


def split_changed_groups(groups, state, cfg):
    """Return (changed, unchanged) mapping base name -> signature."""
    assets = ""
    if adir(cfg.mod_root):
        assets = os.path.join(adir(cfg.mod_root), "Assets", cfg.project or "project")
    pieces = state.get("pieces") or {}
    changed, unchanged = {}, {}
    for base in sorted(groups):
        signature = piece_signature(groups[base], cfg, cfg.armature)
        record = pieces.get(base) or {}
        tpac = record.get("tpac") or (os.path.join(assets, base + "_geo.tpac") if assets else "")
        if record.get("sig") == signature and tpac and os.path.isfile(tpac):
            unchanged[base] = signature
        else:
            changed[base] = signature
    return changed, unchanged


def run_export(context, cfg, operator, objects=None):
    _tex_cache.clear()
    if adir(cfg.mod_root):
        prepared, detail = ensure_editor_asset_folders(cfg)
        if not prepared:
            operator.report({'ERROR'}, detail)
            return {'CANCELLED'}
    if objects is None:
        objs = [ob for ob in list_meshes(visible_only=True) if not excluded_object(ob, cfg)]
    else:
        objs = [ob for ob in objects if ob is not None and ob.type == 'MESH']
    if not objs:
        operator.report({'ERROR'}, "Nothing selected to export")
        return {'CANCELLED'}

    try:
        apply_export_transforms(objs)
    except Exception as exc:
        operator.report({'ERROR'}, 'Cannot apply export transforms: %s' % exc)
        return {'CANCELLED'}
    groups = collect_groups(objs)
    root = resolve_export_root(cfg)
    mod_root = adir(cfg.mod_root)
    if mod_root:
        expected_root = os.path.normcase(os.path.normpath(os.path.join(mod_root, 'AssetSources')))
        actual_root = os.path.normcase(os.path.normpath(root)) if root else ''
        if actual_root != expected_root:
            operator.report({'ERROR'}, "Export path does not match Mod Root")
            return {'CANCELLED'}
    if not root:
        operator.report({'ERROR'}, "Set the export folder, the mod root, or save the .blend")
        return {'CANCELLED'}
    project_dir = ensure_dir(os.path.join(root, cfg.project or "project"))
    fbx_dir = project_dir
    tex_dir = project_dir

    all_materials = []
    seen = set()
    manifest = {
        'generated': datetime.datetime.now().isoformat(timespec='seconds'),
        'blender': bpy.app.version_string,
        'project': cfg.project,
        'export_dir': project_dir,
        'pieces': [],
        'warnings': [],
        'xml_notes': [],
    }
    saved = save_selection()
    exported = 0
    export_armature = None
    if cfg.body_ref is not None and cfg.body_ref.vertex_groups:
        export_armature, matched = resolve_transfer_armature(cfg.body_ref, cfg)
        if export_armature is not None:
            log("export armature: %s (matches %d body groups)" % (export_armature.name, matched))
    try:
        for name, info in sorted(groups.items()):
            base_obj = info['base']
            armature = export_armature or (armature_of(base_obj, cfg) if base_obj else cfg.armature)
            objects = list(info['objects'])
            if base_obj is None:
                manifest['warnings'].append("%s: no base object" % name)
                continue
            targets = objects + ([armature] if armature and armature not in objects else [])
            filepath = os.path.join(fbx_dir, "%s.fbx" % name)
            try:
                export_fbx(filepath, targets, armature)
                info['fbx'] = filepath
                exported += 1
            except Exception as exc:
                manifest['warnings'].append("%s: export failed %s" % (name, exc))
                log("export failed %s: %s" % (name, exc))
                continue

            mats = []
            piece_materials = []
            for obj in objects:
                for slot in obj.material_slots:
                    mat = slot.material
                    if mat is None:
                        continue
                    if mat not in piece_materials:
                        piece_materials.append(mat)
                    if mat not in seen:
                        seen.add(mat)
                        all_materials.append(mat)
            piece_stats = vertex_stats(base_obj)
            mat_rows = []
            for material_index, mat in enumerate(piece_materials):
                tex = resolve_textures(mat, cfg)
                flags = material_flags(mat.name, cfg, tex)
                editor_material = "%s.%d" % (name, material_index)
                mat_rows.append({'material': mat.name,
                                 'editor_material': editor_material,
                                 'flags': flags,
                                 'textures': {k: os.path.basename(v) for k, v in tex.items()}})
            manifest['pieces'].append({
                'name': name,
                'file': os.path.basename(filepath),
                'verts': piece_stats['verts'],
                'lods': [lod for lod, _ in info['lods']],
                'objects': [o.name for o in objects],
                'materials': mat_rows,
                'weights': {
                    'unweighted': piece_stats['unweighted'],
                    'max_influences': piece_stats['max_influences'],
                },
            })
    finally:
        restore_selection(saved)

    copied = copy_textures_for_materials([(m, resolve_textures(m, cfg)) for m in all_materials],
                                         tex_dir, manifest['warnings'])

    module_data_dir = adir(cfg.module_data)
    if not module_data_dir and cfg.mod_root:
        candidate = os.path.join(adir(cfg.mod_root), 'ModuleData')
        if os.path.isdir(candidate):
            module_data_dir = candidate
    xml_names, xml_files = scan_module_xml(module_data_dir)
    missing_xml = [name for name in groups
                   if not is_slim_name(name) and name.lower() not in xml_names]
    snippets, notes = xml_snippets(cfg, groups)
    manifest['xml_notes'] = notes
    if snippets:
        write_text(os.path.join(project_dir, "xml_snippets.txt"),
                   "\n\n".join(snippets) + "\n")
    if cfg.write_xml and snippets and module_data_dir:
        written = write_item_xml(module_data_dir, snippets)
        if written:
            log("items written to %s: %s" % (os.path.join(module_data_dir, 'items.xml'), written))
            manifest['xml_written'] = written
        else:
            log("items were not written: check %s" % os.path.join(module_data_dir, 'items.xml'))

    material_rows = []
    editor_material_rows = {}
    for piece in manifest['pieces']:
        for material in piece['materials']:
            editor_material_rows.setdefault(material['material'], []).append(material['editor_material'])
    mat_csv = ["material,editor_material,diffuse,normal,specular,alpha,two_sided,skinning"]
    skinned_materials = set()
    for info in groups.values():
        for obj in info['objects']:
            if any(m.type == 'ARMATURE' for m in obj.modifiers):
                for slot in obj.material_slots:
                    if slot.material is not None:
                        skinned_materials.add(slot.material)
    for mat in all_materials:
        tex = resolve_textures(mat, cfg)
        flags = material_flags(mat.name, cfg, tex)
        skinning = 'yes' if mat in skinned_materials else 'no'
        row = {
            'material': mat.name,
            'editor_material': '|'.join(editor_material_rows.get(mat.name, [])) or '-',
            'diffuse': os.path.basename(tex.get('d', '')) or '-',
            'normal': os.path.basename(tex.get('n', '')) or '-',
            'specular': os.path.basename(tex.get('s', '')) or '-',
            'alpha': 'yes' if flags['alpha'] else 'no',
            'alpha_source': flags.get('alpha_source', ''),
            'two_sided': 'yes' if flags['two_sided'] else 'no',
            'skinning': skinning,
        }
        material_rows.append(row)
        mat_csv.append(",".join(row[k] for k in ('material', 'editor_material', 'diffuse', 'normal', 'specular',
                                                 'alpha', 'two_sided', 'skinning')))
        if not tex.get('d'):
            manifest['warnings'].append("%s: missing diffuse texture" % mat.name)

    write_json(os.path.join(project_dir, "manifest.json"), manifest)
    write_text(os.path.join(project_dir, "materials.csv"), "\n".join(mat_csv) + "\n")
    write_text(os.path.join(project_dir, "CHECKLIST.md"),
               editor_checklist(cfg, groups, material_rows, {'missing': missing_xml}))
    write_text(os.path.join(project_dir, "xml_missing.txt"),
               "\n".join(missing_xml) + "\n" if missing_xml else "all meshes referenced\n")

    operator.report({'INFO'} if not manifest['warnings'] else {'WARNING'},
                    "Exported %d FBX to %s (%d warnings)" % (exported, project_dir, len(manifest['warnings'])))
    return {'FINISHED'}


def run_validate(cfg, operator):
    _tex_cache.clear()
    objs = [ob for ob in list_meshes(visible_only=False) if not excluded_object(ob, cfg)]
    if not objs:
        operator.report({'WARNING'}, "Nothing to validate")
        return {'CANCELLED'}
    armature = None
    if cfg.body_ref is not None and cfg.body_ref.vertex_groups:
        armature, _matched = resolve_transfer_armature(cfg.body_ref, cfg)
    armature = armature or cfg.armature or armature_of(objs[0], cfg)
    lines = ["VALIDATION %s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), ""]
    problems = 0
    problem_details = []
    for obj in sorted(objs, key=lambda o: o.name.lower()):
        stats = verify_piece(obj, armature)
        materials = [slot.material.name for slot in obj.material_slots if slot.material]
        missing = []
        for mat_name in materials:
            tex = resolve_textures_by_name(mat_name, cfg)
            for kind in ('d', 'n', 's'):
                if not tex.get(kind):
                    missing.append("%s_%s" % (mat_name, kind))
        lod = strip_lod(obj.name)[1]
        flags = []
        if stats['issues']:
            flags.extend(stats['issues'])
        if missing:
            flags.append("missing textures: " + ", ".join(missing[:3]))
        if obj.data.shape_keys is None and lod is None and 'glove' in obj.name.lower():
            flags.append("gloves usually need hand morphs (shape keys)")
        if flags:
            problems += 1
            problem_details.append("%s: %s" % (obj.name, "; ".join(flags)))
        lines.append("%-40s %s" % (obj.name, "; ".join(flags) if flags else "OK"))
    text = "\n".join(lines) + "\n"
    log("\n" + text)
    root = resolve_export_root(cfg)
    if root:
        write_text(os.path.join(root, cfg.project or "project", "validation.txt"), text)
    if problems:
        first_problem = problem_details[0]
        if len(first_problem) > 120:
            first_problem = first_problem[:117] + "..."
        operator.report({'WARNING'}, "Validation: %d problem(s) — %s" % (problems, first_problem))
        log("Validation problems:\n- " + "\n- ".join(problem_details))
    else:
        operator.report({'INFO'}, "Validation: all %d object(s) OK" % len(objs))
    return {'FINISHED'}


def delete_empty_groups(obj):
    used = set()
    for vtx in obj.data.vertices:
        for ge in vtx.groups:
            if ge.weight > 0.0:
                used.add(ge.group)
    removed = 0
    for vg in list(obj.vertex_groups):
        if vg.index not in used:
            obj.vertex_groups.remove(vg)
            removed += 1
    return removed


def assign_rigid(obj, bone_name, clear_others=True):
    """Rigid piece: every vertex 100% on one bone (helmets, plates, shields)."""
    if not bone_name:
        return False
    group = obj.vertex_groups.get(bone_name)
    if group is None:
        group = obj.vertex_groups.new(name=bone_name)
    if clear_others:
        for vg in list(obj.vertex_groups):
            if vg != group:
                obj.vertex_groups.remove(vg)
    indices = [vtx.index for vtx in obj.data.vertices]
    if not indices:
        return False
    group.add(indices, 1.0, 'REPLACE')
    return True


def add_cloth_alpha(obj):
    mesh = obj.data
    attr = None
    if hasattr(mesh, 'color_attributes'):
        attr = mesh.color_attributes.get("Col")
    if attr is not None:
        return False
    if hasattr(mesh, 'color_attributes'):
        try:
            attr = mesh.color_attributes.new(name="Col", type='BYTE_COLOR', domain='POINT')
        except TypeError:
            attr = mesh.color_attributes.new(name="Col", type='BYTE_COLOR', domain='CORNER')
        for element in attr.data:
            element.color = (1.0, 1.0, 1.0, 1.0)
        try:
            mesh.color_attributes.active_color = attr
        except Exception:
            pass
        return True
    return False


def remove_color_attribute(obj):
    removed = False
    if hasattr(obj.data, 'color_attributes'):
        attr = obj.data.color_attributes.get("Col")
        if attr is not None:
            obj.data.color_attributes.remove(attr)
            removed = True
    return removed


def remove_shape_keys(obj):
    if obj.data.shape_keys is None:
        return 0
    count = 0
    for block in reversed(list(obj.data.shape_keys.key_blocks)):
        obj.shape_key_remove(block)
        count += 1
    return count


def action_frame_range(obj):
    """Frame range of an object's action (or of its first NLA strip)."""
    data = obj.animation_data if obj is not None else None
    if data is None:
        return None
    if data.action is not None:
        return tuple(data.action.frame_range)
    for track in data.nla_tracks:
        for strip in track.strips:
            if strip.action is not None:
                return (strip.frame_start, strip.frame_end)
    return None


def sample_frames(armature, count, offset=1):
    """`count` frames taken from the armature animation (first frame is skipped by offset)."""
    count = max(1, int(count))
    bounds = action_frame_range(armature)
    if bounds is None:
        first = bpy.context.scene.frame_start + max(0, int(offset))
        return [first + index for index in range(count)]
    start = int(round(bounds[0])) + max(0, int(offset))
    end = int(round(bounds[1]))
    if end < start:
        start = end
    available = end - start + 1
    if available <= 0:
        return [start] * count
    if available >= count:
        if available == count:
            return list(range(start, end + 1))
        step = (available - 1) / float(count - 1) if count > 1 else 0.0
        return [start + int(round(index * step)) for index in range(count)]
    frames = list(range(start, end + 1))
    while len(frames) < count:
        frames.append(frames[-1])
    return frames


def pick_hand_reference(cfg, armatures=None, exclude_armature=None, body_ref=None):
    """Hand rig reference: covers hand/finger bones, no legs, and its rig is animated."""
    armatures = armatures if armatures is not None else [
        ob for ob in bpy.context.scene.objects if ob.type == 'ARMATURE']
    exclude_armature = exclude_armature if exclude_armature is not None else cfg.armature
    skip_body = body_ref if body_ref is not None else cfg.body_ref
    best = None
    for obj in [ob for ob in bpy.context.scene.objects if ob.type == 'MESH']:
        if obj is skip_body or not obj.vertex_groups:
            continue
        groups = {vg.name for vg in obj.vertex_groups}
        bound = [mod.object for mod in obj.modifiers
                 if mod.type == 'ARMATURE' and mod.object is not None]
        for armature in (bound or armatures):
            if armature is None or armature == exclude_armature:
                continue
            matched = groups & bone_names(armature)
            regions = body_region_hits(matched)
            if 'hand' not in regions or 'pelvis' in regions:
                continue
            score = len(matched) * 10
            if 'hand' in obj.name.lower():
                score += 100
            if action_frame_range(armature) is not None:
                score += 200
            if best is None or score > best[0]:
                best = (score, obj, armature)
    if best is None:
        return None, None
    return best[1], best[2]


REFERENCE_KEYWORDS = ('human', 'skeleton', 'reference', 'handmref', 'hand_ref', 'handref', '_ref', 'ref_')


def looks_like_hand_reference(obj, cfg, body_armature=None):
    """True for helper meshes (hand rig reference) rather than armour pieces."""
    if obj is None or obj.type != 'MESH' or not obj.vertex_groups:
        return False
    rig = None
    for mod in obj.modifiers:
        if mod.type == 'ARMATURE' and mod.object is not None and mod.object is not body_armature:
            rig = mod.object
            break
    if rig is None:
        return False
    matched = {vg.name for vg in obj.vertex_groups} & bone_names(rig)
    regions = body_region_hits(matched)
    return 'hand' in regions and 'pelvis' not in regions


def looks_like_reference_name(obj):
    low = obj.name.lower()
    return any(keyword in low for keyword in REFERENCE_KEYWORDS)


def valid_hand_reference(obj, cfg, body_armature, exclude_ids=()):
    """Structural check: a real hand mesh bound to its own rig, not the body or a piece."""
    if obj is None or obj.type != 'MESH' or not obj.vertex_groups:
        return False
    if id(obj) in exclude_ids:
        return False
    rig = armature_of(obj, cfg)
    if rig is None or rig is body_armature:
        return False
    matched = {vg.name for vg in obj.vertex_groups} & bone_names(rig)
    regions = body_region_hits(matched)
    return 'hand' in regions and 'pelvis' not in regions


def resolve_body_reference(cfg):
    """Body reference mesh + the skeleton the armour is exported on (re-detected if stale)."""
    body = cfg.body_ref
    if body is not None and body.type == 'MESH' and body.vertex_groups:
        armature, _matched = resolve_transfer_armature(body, cfg)
        if armature is not None:
            matched_names = {vg.name for vg in body.vertex_groups} & bone_names(armature)
            regions = body_region_hits(matched_names)
            if sum(1 for region in CORE_REGIONS if region in regions) >= 3:
                return body, armature
    body, armature, _info = pick_body_and_armature(cfg)
    if body is not None:
        armature, _matched = resolve_transfer_armature(body, cfg)
        armature = armature or cfg.armature
        cfg.body_ref = body          # heal a stale panel value
        if armature is not None:
            cfg.armature = armature
        log("body reference re-detected: %s / %s" % (
            body.name, armature.name if armature else "-"))
    return body, armature


def resolve_hand_reference(cfg, body_armature, exclude_objects=(), body_ref=None):
    """Hand reference mesh + hand rig; stale panel values are ignored."""
    exclude_ids = {id(ob) for ob in exclude_objects if ob is not None}
    hand_ref = cfg.hand_ref
    if hand_ref is not None and not valid_hand_reference(hand_ref, cfg, body_armature, exclude_ids):
        log("hand reference '%s' ignored (not a hand mesh for this scene)" % hand_ref.name)
        hand_ref = None
    hand_armature = armature_of(hand_ref, cfg) if hand_ref is not None else None
    if hand_ref is None or hand_armature is None:
        picked_ref, picked_armature = pick_hand_reference(
            cfg, exclude_armature=body_armature, body_ref=body_ref)
        if picked_ref is not None:
            hand_ref, hand_armature = picked_ref, picked_armature
    if hand_ref is not None:
        cfg.hand_ref = hand_ref
    return hand_ref, hand_armature


def is_gloves_mesh(obj):
    """True only for a base glove mesh (never a LOD), any name separator."""
    if obj is None or obj.type != 'MESH':
        return False
    return strip_lod(obj.name)[1] is None and piece_slot(obj.name) == 'gloves'


def is_morph_target(obj, cfg, body_armature, strict=True):
    """A base '<something>_glove' mesh we may bake morphs on."""
    if not is_gloves_mesh(obj):
        return False
    if obj is cfg.body_ref:
        return False
    if looks_like_reference_name(obj):
        return False
    if strict:
        if obj is cfg.hand_ref or looks_like_hand_reference(obj, cfg, body_armature):
            return False
    return True


HAND_WEIGHT_TOKENS = ('hand', 'palm', 'finger', 'thumb')
BRACER_HAND_RATIO = 0.25


def glove_hand_weight_ratio(obj):
    """Share of the weight mass that follows hand, palm or finger bones.

    Returns -1 when the mesh has no weights yet (unknown, keep glove behaviour).
    """
    total = 0.0
    hand = 0.0
    for vertex in obj.data.vertices:
        for element in vertex.groups:
            name = obj.vertex_groups[element.group].name.lower()
            total += element.weight
            if any(token in name for token in HAND_WEIGHT_TOKENS):
                hand += element.weight
    return (hand / total) if total > 0.0 else -1.0


def bracer_info(obj, threshold=BRACER_HAND_RATIO):
    """(is_bracer, hand_ratio) for a glove mesh.

    A bracer covers the forearm only, so almost nothing follows the hand bones;
    the game then keeps the bare palms visible and finger morphs are pointless.
    """
    if obj is None or obj.type != 'MESH' or not is_gloves_mesh(obj):
        return False, -1.0
    ratio = glove_hand_weight_ratio(obj)
    if ratio < 0.0:
        return False, ratio
    return ratio < threshold, ratio


def split_bracer_targets(gloves):
    """(gloves to morph, notes about skipped bracers)."""
    kept = []
    notes = []
    for obj in gloves:
        is_bracer, ratio = bracer_info(obj)
        if is_bracer:
            notes.append("bracer %s: morphs skipped (hand weight %d%%)" % (
                obj.name, int(round(ratio * 100))))
        else:
            kept.append(obj)
    return kept, notes


def morph_targets(context, cfg, body_armature=None):
    """Return every eligible base mesh named '<something>_glove', regardless of selection."""
    if body_armature is None:
        body_armature = resolve_body_reference(cfg)[1]
    hand_ref = getattr(cfg, "hand_ref", None)
    if hand_ref is not None and not valid_hand_reference(hand_ref, cfg, body_armature):
        log("hand source '%s' ignored for morph targets" % hand_ref.name)
        cfg.hand_ref = None
    gloves = [ob for ob in bpy.context.scene.objects
              if object_visible(ob) and is_morph_target(ob, cfg, body_armature, strict=True)]
    if not gloves:
        gloves = [ob for ob in bpy.context.scene.objects
                  if object_visible(ob) and is_morph_target(ob, cfg, body_armature, strict=False)]
    kept, notes = split_bracer_targets(gloves)
    return sorted(kept, key=lambda ob: ob.name.lower()), notes


def _max_coord_delta(coords, rest):
    try:
        import numpy as np
        first = np.asarray(coords, dtype=np.float32)
        second = np.asarray(rest, dtype=np.float32)
        size = min(first.size, second.size) // 3 * 3
        if size == 0:
            return 0.0
        return float(np.abs(first[:size] - second[:size]).max())
    except Exception:
        best = 0.0
        limit = min(len(coords), len(rest))
        for index in range(0, limit, 3):
            delta = (abs(coords[index] - rest[index]) +
                     abs(coords[index + 1] - rest[index + 1]) +
                     abs(coords[index + 2] - rest[index + 2]))
            if delta > best:
                best = delta
        return best


def snapshot_groups(obj):
    """{group_name: {vertex_index: weight}} for restoring weights later."""
    index_name = {vg.index: vg.name for vg in obj.vertex_groups}
    snapshot = {name: {} for name in index_name.values()}
    for vtx in obj.data.vertices:
        for element in vtx.groups:
            name = index_name.get(element.group)
            if name is not None:
                snapshot[name][vtx.index] = element.weight
    return snapshot


def restore_groups(obj, snapshot):
    clear_vertex_groups(obj)
    for name, weights in snapshot.items():
        group = obj.vertex_groups.new(name=name)
        for index, weight in weights.items():
            group.add([index], weight, 'REPLACE')


def make_deformable(obj):
    """Un-hide an object temporarily so its animation is evaluated; returns restore state."""
    if obj is None:
        return []
    states = []
    for target in (obj, getattr(obj, "original", None)):
        if target is None or any(target is state[0] for state in states):
            continue
        try:
            states.append((target, target.hide_viewport, target.hide_get()))
        except Exception:
            continue
    for target, _viewport, _hidden in states:
        try:
            target.hide_viewport = False
            target.hide_set(False)
        except Exception:
            pass
    return states


def restore_visibility(states):
    for target, hide_viewport, hidden in states:
        try:
            target.hide_viewport = hide_viewport
            target.hide_set(hidden)
        except Exception:
            pass


def ensure_action_slot(armature):
    """Blender 5.0 slotted actions: without a slot the action does not animate."""
    data = getattr(armature, "animation_data", None)
    if data is None or data.action is None:
        return False
    if getattr(data, "action_slot", None) is not None:
        return True
    slots = list(getattr(data.action, "slots", []) or [])
    if not slots:
        return False
    for slot in slots:
        try:
            data.action_slot = slot
            log("action slot assigned: %s" % getattr(slot, "identifier", "?"))
            return True
        except Exception:
            continue
    return False


def _evaluated_coords(context, obj):
    """Vertex coordinates of the object as deformed by its modifier stack right now."""
    context.view_layer.update()
    depsgraph = context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(depsgraph)
    mesh = bpy.data.meshes.new_from_object(evaluated, depsgraph=depsgraph)
    coords = [0.0] * (len(mesh.vertices) * 3)
    mesh.vertices.foreach_get("co", coords)
    bpy.data.meshes.remove(mesh)
    return coords


def _anchor_to_rest(coords, rest_pose, rest_mesh):
    """Remove the hand-rig bind offset so keys are relative to the glove's own rest mesh."""
    try:
        import numpy as np
        pos = np.asarray(coords, dtype=np.float32)
        pose = np.asarray(rest_pose, dtype=np.float32)
        rest = np.asarray(rest_mesh, dtype=np.float32)
        size = min(pos.size, pose.size, rest.size) // 3 * 3
        result = np.empty(size, dtype=np.float32)
        result[:] = pos[:size] - pose[:size] + rest[:size]
        return result.tolist()
    except Exception:
        limit = min(len(coords), len(rest_pose), len(rest_mesh))
        result = list(coords)
        for index in range(limit):
            result[index] = coords[index] - rest_pose[index] + rest_mesh[index]
        return result


def apply_morph_keys(target, items, replace=True):
    """items = [(name, coords)] -> shape keys on the target mesh, all at value 0."""
    if target.data.shape_keys is None:
        target.shape_key_add(name="Basis", from_mix=False)
    if replace:
        for block in list(target.data.shape_keys.key_blocks)[1:]:
            target.shape_key_remove(block)
    basis = target.data.shape_keys.key_blocks[0]
    written = 0
    for name, coords in items:
        key = target.shape_key_add(name=name, from_mix=False)
        key.data.foreach_set("co", coords)
        key.value = 0.0
        key.mute = False
        try:
            key.relative_key = basis  # deltas from the rest mesh, not from a neighbour
        except Exception:
            pass
        written += 1
    target.show_only_shape_key = False
    try:
        target.active_shape_key_index = 0
    except Exception:
        pass
    for block in target.data.shape_keys.key_blocks:
        if block.name != "Basis":
            block.value = 0.0
    return written


def _morph_one(context, target, cfg, hand_ref, hand_armature, body_ref, body_armature,
               frames, rest_frame, operator):
    """hand rig -> 25 baked shapes -> back on the body rig -> write the keys."""
    if target is hand_ref:
        raise RuntimeError("the target is the hand reference itself")
    saved = save_selection()
    frame_before = context.scene.frame_current
    original_groups = snapshot_groups(target)
    original_armature = None
    for mod in target.modifiers:
        if mod.type == 'ARMATURE' and mod.object is not None:
            original_armature = mod.object
            break
    disabled = [(mod, mod.show_viewport) for mod in target.modifiers if mod.type != 'ARMATURE']
    visibility = make_deformable(hand_armature)
    if not ensure_action_slot(hand_armature):
        log("morphs: warning - '%s' has no active action/slot" % hand_armature.name)
    written = 0
    largest = 0.0
    bind_offset = 0.0
    reweighted = False
    sizes = []
    try:
        for mod, _visible in disabled:
            mod.show_viewport = False
        if target.data.shape_keys is not None:
            for block in target.data.shape_keys.key_blocks:
                block.value = 0.0

        clear_vertex_groups(target)
        if cfg.morph_transfer_weights or not hand_ref.vertex_groups:
            transfer_one(hand_ref, target, cfg)
        postprocess_one(target, cfg)
        ensure_armature_modifier(target, hand_armature)
        hand_bones = bone_names(hand_armature)
        matched = {vg.name for vg in target.vertex_groups} & hand_bones
        if not matched:
            raise RuntimeError("no hand-rig weights landed on the mesh")
        log("morphs: '%s' -> hand rig '%s' (%d groups matched)" % (
            target.name, hand_armature.name, len(matched)))

        rest_mesh = [0.0] * (len(target.data.vertices) * 3)
        target.data.vertices.foreach_get("co", rest_mesh)
        context.scene.frame_set(rest_frame)
        rest_pose = _evaluated_coords(context, target)
        bind_offset = _max_coord_delta(rest_pose, rest_mesh)
        baked = []
        sizes = []
        for frame in frames:
            context.scene.frame_set(frame)
            context.view_layer.update()
            context.evaluated_depsgraph_get().update()
            coords = _evaluated_coords(context, target)
            if cfg.morph_remove_bind_offset:
                coords = _anchor_to_rest(coords, rest_pose, rest_mesh)
            baked.append(coords)
            size = _max_coord_delta(coords, rest_mesh)
            sizes.append(size)
            largest = max(largest, size)
        if largest < 1e-5:
            raise RuntimeError("hand rig does not deform the mesh at the sampled frames")
        distinct = len({round(size, 5) for size in sizes})
        if distinct < 2:
            raise RuntimeError(
                "every sampled frame produced the same shape - the hand animation is not playing "
                "(frames %d..%d, %.4f m). Check that the armature is visible and its action is active"
                % (frames[0], frames[-1], largest))

        if cfg.morph_reweight_body and body_ref is not None and body_armature is not None:
            clear_vertex_groups(target)
            transfer_one(body_ref, target, cfg)
            smooth_one(target, cfg)
            postprocess_one(target, cfg)
            ensure_armature_modifier(target, body_armature)
            reweighted = True
            log("morphs: '%s' -> back on '%s' (%d groups)" % (
                target.name, body_armature.name, len(target.vertex_groups)))
        else:
            restore_groups(target, original_groups)
            if original_armature is not None:
                ensure_armature_modifier(target, original_armature)

        items = [("Morph_%02d" % (index + 1), values) for index, values in enumerate(baked)]
        written = apply_morph_keys(target, items, replace=cfg.morph_replace)
    finally:
        for mod, visible in disabled:
            mod.show_viewport = visible
        context.scene.frame_set(frame_before)
        restore_visibility(visibility)
        restore_selection(saved)
    return {'keys': written, 'largest': largest, 'bind_offset': bind_offset,
            'reweighted': reweighted, 'sizes': sizes}


def morph_keys(obj):
    if obj is None or obj.data.shape_keys is None:
        return []
    return list(obj.data.shape_keys.key_blocks)[1:]


def preview_morph(context, cfg, index):
    """Show one morph at a time: key[index] = 1, all others 0."""
    objs = preview_morph_targets(context, cfg)
    if not objs:
        return 0, 0
    shown = 0
    total = 0
    for obj in objs:
        keys = morph_keys(obj)
        if not keys:
            continue
        total = max(total, len(keys))
        obj.show_only_shape_key = False
        clamped = max(1, min(int(index), len(keys)))
        for position, key in enumerate(keys, 1):
            key.value = 1.0 if position == clamped else 0.0
        shown = clamped
    return shown, total


def reset_morph_preview(context, cfg):
    objs = preview_morph_targets(context, cfg)
    for obj in objs:
        for key in morph_keys(obj):
            key.value = 0.0
    return len(objs)


def _closest_pair(all_values):
    """(name_a, name_b, rms) of the two most similar morph data blocks (or None)."""
    if len(all_values) < 2:
        return None
    try:
        import numpy as np
        arrays = [np.asarray(values, dtype=np.float32) for values in all_values]
        names = ["Morph_%02d" % (index + 1) for index in range(len(arrays))]
        best = None
        for first in range(len(arrays)):
            for second in range(first + 1, len(arrays)):
                diff = arrays[first] - arrays[second]
                rms = float(np.sqrt((diff * diff).mean()))
                if best is None or rms < best[2]:
                    best = (names[first], names[second], rms)
        return best
    except Exception:
        return None


_PREVIEW_JOB = {"timer": None, "index": 0, "total": 0, "targets": [], "hidden_meshes": []}


def _hide_non_preview_meshes(targets, cfg):
    """Show gloves with the base armour layer, without LOD or reference clutter."""
    target_set = set(targets)
    saved = []
    for obj in bpy.context.scene.objects:
        if obj.type != 'MESH' or obj in target_set:
            continue
        _base_name, lod_index = strip_lod(obj.name)
        is_helper = (obj is cfg.body_ref or obj is getattr(cfg, 'hand_ref', None)
                     or looks_like_reference_name(obj))
        if lod_index is None and not is_helper:
            continue
        try:
            was_hidden = obj.hide_get()
            saved.append((obj, was_hidden))
            if not was_hidden:
                obj.hide_set(True)
        except (ReferenceError, RuntimeError):
            pass
    return saved


def _restore_preview_meshes(hidden_meshes):
    """Restore precisely the viewport visibility present before Morph preview."""
    for obj, was_hidden in hidden_meshes:
        try:
            obj.hide_set(was_hidden)
        except (ReferenceError, RuntimeError):
            pass


def _redraw_preview_areas():
    try:
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type in ('VIEW_3D', 'PROPERTIES'):
                    area.tag_redraw()
    except Exception:
        pass


def _preview_tick():
    """Timer callback: show one morph per tick so the animation becomes visible."""
    job = _PREVIEW_JOB
    if not job["targets"] or job["total"] <= 0:
        return None
    job["index"] += 1
    if job["index"] > job["total"]:
        job["index"] = 1
    for obj in job["targets"]:
        keys = morph_keys(obj)
        for position, key in enumerate(keys, 1):
            key.value = 1.0 if position == job["index"] else 0.0
        obj.show_only_shape_key = False
    _redraw_preview_areas()
    return 0.45


def start_morph_playback(context, cfg):
    """Play Morph_01..N in the viewport so the poses are visible."""
    stop_morph_playback(reset=False)
    targets = [ob for ob in preview_morph_targets(context, cfg) if morph_keys(ob)]
    if not targets:
        return 0
    total = max(len(morph_keys(ob)) for ob in targets)
    hidden_meshes = _hide_non_preview_meshes(targets, cfg)
    _PREVIEW_JOB.update({"index": 0, "total": total, "targets": targets,
                         "hidden_meshes": hidden_meshes})
    _redraw_preview_areas()
    try:
        bpy.app.timers.register(_preview_tick, first_interval=0.05, persistent=True)
    except Exception as exc:
        _restore_preview_meshes(_PREVIEW_JOB["hidden_meshes"])
        _PREVIEW_JOB.update({"index": 0, "total": 0, "targets": [], "hidden_meshes": []})
        _redraw_preview_areas()
        log("cannot start morph playback: %s" % exc)
        return 0
    return total


def stop_morph_playback(reset=True):
    try:
        if bpy.app.timers.is_registered(_preview_tick):
            bpy.app.timers.unregister(_preview_tick)
    except Exception:
        pass
    if reset:
        for obj in _PREVIEW_JOB["targets"]:
            for key in morph_keys(obj):
                key.value = 0.0
    _restore_preview_meshes(_PREVIEW_JOB["hidden_meshes"])
    _PREVIEW_JOB.update({"index": 0, "total": 0, "targets": [], "hidden_meshes": []})
    _redraw_preview_areas()


def _farthest_pair(all_values):
    if len(all_values) < 2:
        return None
    try:
        import numpy as np
        arrays = [np.asarray(values, dtype=np.float32) for values in all_values]
        names = ["Morph_%02d" % (index + 1) for index in range(len(arrays))]
        best = None
        for first in range(len(arrays)):
            for second in range(first + 1, len(arrays)):
                diff = arrays[first] - arrays[second]
                rms = float(np.sqrt((diff * diff).mean()))
                if best is None or rms > best[2]:
                    best = (names[first], names[second], rms)
        return best
    except Exception:
        return None


def morph_report_lines(obj):
    """Per-key displacement and duplicate detection for one mesh."""
    keys = morph_keys(obj)
    if not keys:
        return ["%s: no Morph_* shape keys" % obj.name]
    vertex_count = len(obj.data.vertices)
    basis = [0.0] * (vertex_count * 3)
    obj.data.vertices.foreach_get("co", basis)
    sizes = []
    all_values = []
    previous = basis
    lines = ["%s: %d morph keys" % (obj.name, len(keys))]
    for key in keys:
        values = [0.0] * (vertex_count * 3)
        key.data.foreach_get("co", values)
        size = _max_coord_delta(values, basis)
        step = _max_coord_delta(values, previous)
        sizes.append(size)
        mean_size = sum(abs(values[index] - basis[index]) for index in range(0, len(values), 3)) / max(1, len(values) // 3)
        lines.append("  %-10s value=%.2f  max_delta=%.4f m  mean_delta=%.4f m  step_from_prev=%.4f m" % (
            key.name, key.value, size, mean_size, step))
        previous = values
        all_values.append(values)
    pin = bool(getattr(obj, "show_only_shape_key", False))
    basis = obj.data.shape_keys.key_blocks[0]
    foreign_relative = [key.name for key in keys if key.relative_key is not None
                        and key.relative_key.name != basis.name]
    muted = [key.name for key in keys if getattr(key, "mute", False)]
    lines.append("  show_only_shape_key=%s  basis=%r  foreign_relative_keys=%d  muted=%d" % (
        pin, basis.name, len(foreign_relative), len(muted)))
    if pin:
        lines.append("  PROBLEM: 'Show only active shape key' is ON - value changes are invisible")
    if foreign_relative:
        lines.append("  PROBLEM: keys use a foreign relative_key: %s" % ", ".join(foreign_relative[:4]))
    distinct = len({round(size, 5) for size in sizes})
    lines.append("  distinct max_deltas: %d of %d, min=%.4f max=%.4f" % (
        distinct, len(sizes), min(sizes), max(sizes)))
    closest = _closest_pair(all_values)
    farthest = _farthest_pair(all_values)
    if closest:
        lines.append("  closest two keys: %s vs %s -> RMS difference %.4f m" % closest)
        if closest[2] < 0.001:
            lines.append("  PROBLEM: these two morphs are practically identical")
    if farthest:
        lines.append("  most different keys: %s vs %s -> RMS difference %.4f m" % farthest)
    if distinct < 2:
        lines.append("  PROBLEM: all morphs are identical - the animation did not play during the bake")
    return lines


def has_morph_keys(obj):
    """Whether a mesh already contains generated Morph_* shape keys."""
    return any(key.name.startswith('Morph_') for key in morph_keys(obj))


def is_legacy_glove_morph_mesh(obj):
    """Old singular '*_glove' mesh with existing morphs; playback compatibility only."""
    if obj is None or obj.type != 'MESH':
        return False
    return strip_lod(obj.name)[1] is None and piece_slot(obj.name) == 'gloves' and has_morph_keys(obj)


def preview_morph_targets(context, cfg):
    """All generated glove morph meshes, independent of selection or active object.

    Both '*_glove' and the older '*_gloves' names are supported.
    """
    return sorted([ob for ob in bpy.context.scene.objects
                   if (is_gloves_mesh(ob) or is_legacy_glove_morph_mesh(ob))
                   and object_visible(ob)
                   and ob is not cfg.body_ref and not looks_like_reference_name(ob)],
                  key=lambda ob: ob.name.lower())


def make_morph_targets(context, cfg, operator):
    """One button: find the gloves, bind them to the hand rig, bake 25 shapes, put them back.

    Targets are the selected meshes, or every `*_glove` mesh when nothing usable is selected.
    The keys are written after the glove is re-weighted to the body skeleton.
    """
    body_ref, body_armature = resolve_body_reference(cfg)
    targets, notes = morph_targets(context, cfg, body_armature)
    for note in notes:
        operator.report({'INFO'}, note)
    if not targets:
        if notes:
            operator.report({'INFO'}, "Glove meshes are bracers: morphs are not needed")
            return {'FINISHED'}
        operator.report({'ERROR'},
                        "No glove meshes found - name them '<something>_glove'")
        return {'CANCELLED'}
    hand_ref, hand_armature = resolve_hand_reference(
        cfg, body_armature, exclude_objects=targets, body_ref=body_ref)
    if hand_ref is None or hand_armature is None:
        operator.report({'ERROR'},
                        "No hand reference found - activate the hand mesh and press 'Use active as hand ref'")
        return {'CANCELLED'}
    if hand_armature == body_armature:
        operator.report({'ERROR'}, "Hand rig and body skeleton are the same armature")
        return {'CANCELLED'}
    cfg.hand_ref = hand_ref
    bounds = action_frame_range(hand_armature)
    if bounds is None:
        operator.report({'WARNING'},
                        "Armature '%s' has no action; sampling scene frames instead" % hand_armature.name)
    frames = sample_frames(hand_armature, cfg.morph_count, cfg.morph_frame_offset)
    rest_frame = int(round(bounds[0])) if bounds else context.scene.frame_start
    log("morphs: targets=%s | hand=%s/%s | body=%s/%s | frames=%s" % (
        [ob.name for ob in targets], hand_ref.name, hand_armature.name,
        body_ref.name if body_ref else "-", body_armature.name if body_armature else "-", frames))
    for note in notes:
        log("morphs: " + note)

    done = []
    failures = []
    lines = ["frames: %d (%d..%d)" % (len(frames), frames[0], frames[-1]),
             "hand source: %s / %s" % (hand_ref.name, hand_armature.name),
             "body: %s / %s" % (body_ref.name if body_ref else "-",
                                body_armature.name if body_armature else "-")]
    for target in targets:
        try:
            info = _morph_one(context, target, cfg, hand_ref, hand_armature,
                              body_ref, body_armature, frames, rest_frame, operator)
            details = "max %.3f m" % info['largest']
            if info['bind_offset'] > 1e-4:
                details += ", bind offset %.4f m removed" % info['bind_offset']
            if info['reweighted']:
                details += ", back on %s" % body_armature.name
            done.append(target.name)
            sizes = info.get('sizes') or []
            if sizes:
                details += " | frames: " + ", ".join("%.3f" % value for value in sizes[:3]) + " ..."
            lines.append("%s: %d morphs, values 0 (%s)" % (target.name, info['keys'], details))
        except Exception as exc:
            failures.append("%s: %s" % (target.name, exc))
            lines.append("%s: FAILED - %s" % (target.name, exc))
            log("morphs failed for %s: %s" % (target.name, exc))

    cfg.log_text = "\n".join(lines)
    if failures:
        operator.report({'WARNING'}, "Morphs: %d ok, %d failed - %s" % (
            len(done), len(failures), "; ".join(failures[:2])))
    else:
        operator.report({'INFO'}, "Morphs: %d keys on %s (values 0)" % (
            25, ", ".join(done)))
    if done:
        cfg.morph_preview_index = 0
        first = next(ob for ob in targets if ob.name in done)
        for ob in bpy.context.view_layer.objects:
            ob.select_set(False)
        first.select_set(True)
        context.view_layer.objects.active = first
    return {'FINISHED'} if done else {'CANCELLED'}


def join_morphs(context, target, sources, operator):
    """Turn already-existing Morph_* meshes into shape keys of the active mesh."""
    if target is None or target.type != 'MESH':
        operator.report({'ERROR'}, "Activate the base mesh (with armature) first")
        return {'CANCELLED'}
    sources = sorted([ob for ob in sources if ob is not target and ob.type == 'MESH'],
                     key=lambda ob: ob.name)
    if not sources:
        operator.report({'ERROR'}, "Select the morph meshes too")
        return {'CANCELLED'}
    count = len(target.data.vertices)
    items = []
    for src in sources:
        if len(src.data.vertices) != count:
            log("skip %s: %d verts vs %d" % (src.name, len(src.data.vertices), count))
            continue
        coords = [0.0] * (count * 3)
        src.data.vertices.foreach_get("co", coords)
        items.append((src.name, coords))
    if not items:
        operator.report({'ERROR'}, "No morph mesh matches the target vertex count")
        return {'CANCELLED'}
    saved = save_selection()
    try:
        applied = apply_morph_keys(target, items, replace=context.scene.blcfg.morph_replace)
    finally:
        restore_selection(saved)
    operator.report({'INFO'}, "Joined %d shape(s) into %s" % (applied, target.name))
    return {'FINISHED'}


def delete_morphs(context, objects, operator, cfg):
    """Delete Morph_* shape keys (and optionally leftover Morph_* objects)."""
    removed_keys = 0
    touched = 0
    for obj in objects:
        if obj.type != 'MESH' or obj.data.shape_keys is None:
            continue
        blocks = [block for block in list(obj.data.shape_keys.key_blocks)
                  if block.name.lower().startswith("morph")]
        if not blocks and not cfg.morph_only_named:
            blocks = list(obj.data.shape_keys.key_blocks)[1:]
        for block in blocks:
            obj.shape_key_remove(block)
            removed_keys += 1
        if obj.data.shape_keys is not None and len(obj.data.shape_keys.key_blocks) == 1:
            obj.shape_key_remove(obj.data.shape_keys.key_blocks[0])
        touched += 1
    removed_objects = 0
    if cfg.morph_delete_objects:
        for obj in [ob for ob in context.scene.objects
                    if ob.type == 'MESH' and ob.name.lower().startswith("morph_")
                    and ob not in objects]:
            bpy.data.objects.remove(obj, do_unlink=True)
            removed_objects += 1
    operator.report({'INFO'}, "Removed %d morph key(s) from %d mesh(es), %d object(s)" % (
        removed_keys, touched, removed_objects))
    return {'FINISHED'}


def build_high_low_pairs(scene):
    high, low = {}, {}
    for obj in scene.objects:
        if obj.type != 'MESH':
            continue
        if obj.name.lower().endswith('_high'):
            high[obj.name[:-5]] = obj
        elif obj.name.lower().endswith('_low'):
            low[obj.name[:-4]] = obj
    return [(low[k], high[k], k) for k in low if k in high]


def autofill_paths_from_mod_root(cfg):
    """Fill standard Bannerlord paths from Mod Root without replacing custom paths."""
    mod_root = adir(cfg.mod_root)
    if not mod_root:
        return
    if not cfg.module_data:
        cfg.module_data = os.path.join(mod_root, "ModuleData")
    if not cfg.export_root:
        cfg.export_root = os.path.join(mod_root, "AssetSources")
    modules_dir = os.path.dirname(mod_root)
    game_root = os.path.dirname(modules_dir) if os.path.basename(modules_dir).lower() == 'modules' else ''
    if game_root and not cfg.kit_root:
        cfg.kit_root = game_root


def on_mod_root_changed(self, _context):
    autofill_paths_from_mod_root(self)


_MODULE_DATA_TEMPLATES = {
    'action_sets.xml': '<!--You can add new or override old action sets by adding nodes to this xml. For examples please refer to: Native/ModuleData/action_sets.xml.-->\n<action_sets>\n\t<replace_this_with_actual_nodes/>\n</action_sets>\n',
    'action_types.xml': '<!--You can add new or override old action types by adding nodes to this xml. For examples please refer to: Native/ModuleData/action_types.xml.-->\n<action_types>\n\t<replace_this_with_actual_nodes/>\n</action_types>\n',
    'collision_infos.xml': '<!--Collision infos defined particles & sound effects for combat collisions. You can add new or override old collision data by adding nodes to this xml.\nFor examples please refer to: Native/ModuleData/collision_infos.xml.-->\n<collision_infos>\n\t<replace_this_with_actual_nodes/>\n</collision_infos>\n',
    'face_animations.xml': '<!--You can add new or override old face animations by adding nodes to this xml. For examples please refer to: Native/ModuleData/voices.xml.-->\n<face_animation_records>\n\t<replace_this_with_actual_nodes/>\n</face_animation_records>\n',
    'physics_materials.xml': '<!--You can add new or override old physics materials by adding nodes to this xml. For examples please refer to: Native/ModuleData/physics_materials.xml.-->\n<physics_materials>\n\t<replace_this_with_actual_nodes/>\n</physics_materials>\n',
    'combat_parameters.xml': '<!--You can add new or override old animation based combat parameters by adding nodes to this xml. For examples please refer to: Native/ModuleData/combat_parameters.xml.-->\n<definitions>\n\t<replace_this_with_actual_nodes/>\n</definitions>\n',
    'item_holsters.xml': '<!--Item holsters define the position of not-used weapons on agents. You can add new or override old item holster parameters by adding nodes to this xml.\nFor examples please refer to: Native/ModuleData/item_holsters.xml.-->\n<item_holsters>\n\t<replace_this_with_actual_nodes/>\n</item_holsters>\n',
    'native_parameters.xml': '<!--You can add new or override old native combat parameters by adding nodes to this xml. For examples please refer to: Native/ModuleData/native_parameters.xml.-->\n<native_parameters>\n\t<replace_this_with_actual_nodes/>\n</native_parameters>\n',
    'skins.xml': '<!--This xml defines the body parameters for the agents like head morphs, voice types, beard, hair, eye, teeth meshes, eye colors etc.\nYou can add new or override old skin types by adding nodes to this xml. For examples please refer to: Native/ModuleData/skins.xml.-->\n<skins>\n\t<replace_this_with_actual_nodes/>\n</skins>\n',
    'items.xml': '<?xml version="1.0" encoding="utf-8"?>\n<!--You can add new or override old items(weapons and armors) by adding nodes to this xml.\nFor examples please refer to: SandBoxCore/ModuleData/spitems/arm_armors.xml.-->\n<Items/>\n',
    'partyTemplates.xml': '<?xml version="1.0" encoding="utf-8"?>\n<!--You can add new or override old party templates by adding nodes to this xml. For examples please refer to: SandBox/ModuleData/partyTemplates.xml.-->\n<partyTemplates/>\n',
    'spclans.xml': '<?xml version="1.0" encoding="utf-8"?>\n<!--You can add new or override old clan data by adding nodes to this xml. For examples please refer to: SandBoxCore/ModuleData/spclans.xml.-->\n<Factions/>\n',
    'spcultures.xml': '<?xml version="1.0" encoding="utf-8"?>\n<!--You can add new or override old culture data by adding nodes to this xml. For examples please refer to: SandBoxCore/ModuleData/spcultures.xml.-->\n<SPCultures/>\n',
    'spkingdoms.xml': '<?xml version="1.0" encoding="utf-8"?>\n<!--You can add new or override old kingdom data by adding nodes to this xml. For examples please refer to: SandBoxCore/ModuleData/spkingdoms.xml.-->\n<Kingdoms/>\n',
    'spnpccharacters.xml': '<?xml version="1.0" encoding="utf-8"?>\n<!--You can add new or override old npc characters by adding nodes to this xml. For examples please refer to: SandBoxCore/ModuleData/spnpccharacters.xml, SandBox/ModuleData/lords.xml-->\n<NPCCharacters/>\n',
    'spworkshops.xml': '<?xml version="1.0" encoding="utf-8"?>\n<!--You can add new or override old workshop data by adding nodes to this xml. For examples please refer to: SandBox/ModuleData/spworkshops.xml.-->\n<WorkshopTypes/>\n',
    'settlements.xml': '<?xml version="1.0" encoding="utf-8"?>\n<!--You can add new or override old settlement data by adding nodes to this xml. For examples please refer to: SandBox/ModuleData/settlements.xml.-->\n<Settlements/>\n',
}


def _installed_module_version(modules_folder, module_id):
    """Read the installed module version so generated dependencies match this game."""
    submodule = os.path.join(modules_folder, module_id, 'SubModule.xml')
    try:
        with open(submodule, 'r', encoding='utf-8') as handle:
            match = re.search(r'<Version\s+value\s*=\s*["\']([^"\']+)["\']', handle.read())
        return match.group(1) if match else ''
    except OSError:
        return ''


def _module_submodule_xml(module_id, module_name, versions):
    xml_nodes = [('Items', 'items'), ('SPCultures', 'spcultures'), ('NPCCharacters', 'spnpccharacters'), ('partyTemplates', 'partyTemplates'), ('Kingdoms', 'spkingdoms'), ('Factions', 'spclans'), ('WorkshopTypes', 'spworkshops'), ('Settlements', 'settlements')]
    dependencies = ('Native', 'SandBoxCore', 'Sandbox', 'CustomBattle', 'StoryMode')
    blocks = []
    for node_id, path in xml_nodes:
        blocks.append('\t\t<XmlNode>\n\t\t\t<XmlName id="%s" path="%s"/>\n\t\t\t<IncludedGameTypes>\n\t\t\t\t<GameType value="Campaign"/>\n\t\t\t\t<GameType value="CampaignStoryMode"/>\n\t\t\t</IncludedGameTypes>\n\t\t</XmlNode>' % (node_id, path))
    dependency_lines = []
    for dependency in dependencies:
        version = versions.get(dependency, '')
        if version:
            dependency_lines.append('\t\t<DependedModule Id="%s" DependentVersion="%s" Optional="false"/>' % (dependency, version))
        else:
            dependency_lines.append('\t\t<DependedModule Id="%s"/>' % dependency)
    module_version = versions.get('Native', '') or 'v1.5.7'
    return '<Module>\n\t<Name value="%s"/>\n\t<Id value="%s"/>\n\t<Version value="%s"/>\n\t<DefaultModule value="false"/>\n\t<SingleplayerModule value="true"/>\n\t<MultiplayerModule value="false"/>\n\t<ModuleCategory value="Singleplayer"/>\n\t<ModuleType value="Community"/>\n\t<Official value="false"/>\n\t<DependedModules>\n%s\n\t</DependedModules>\n\t<SubModules/>\n\t<Xmls>\n%s\n\t</Xmls>\n</Module>\n' % (module_name, module_id, module_version, '\n'.join(dependency_lines), '\n'.join(blocks))


def _module_project_xml():
    return '<base type="solution">\n\t<Module id="soln_physics_materials" name="ModuleData/physics_materials.xml" type="physics_material"/>\n\t<Module id="soln_collision_infos" name="ModuleData/collision_infos.xml" type="collision_infos"/>\n\t<Module id="soln_face_animation_records" name="ModuleData/face_animations.xml" type="face_animation_record"/>\n\t<Module id="soln_action_sets" name="ModuleData/action_sets.xml" type="action_set"/>\n\t<Module id="soln_action_sets" name="ModuleData/action_types.xml" type="action_type"/>\n\t<Module id="soln_combat_system" name="ModuleData/combat_parameters.xml" type="animation_combat_parameters"/>\n\t<Module id="soln_combat_system" name="ModuleData/native_parameters.xml" type="native_parameters"/>\n\t<Module id="soln_item_holsters" name="ModuleData/item_holsters.xml" type="item_holsters"/>\n\t<Module id="soln_skins" name="ModuleData/skins.xml" type="skin"/>\n</base>\n'


def modules_folder_from_cfg(cfg):
    parent = adir(getattr(cfg, "new_module_parent", ""))
    if parent and os.path.basename(parent).lower() == "modules":
        return parent
    if _DEFAULT_MODULES_FOLDER:
        return _DEFAULT_MODULES_FOLDER
    root = game_root_from_config(cfg)
    return os.path.join(root, "Modules") if root else ""


VANILLA_MODULES = {"native", "sandboxcore", "sandbox", "custombattle", "storymode",
                   "multiplayer", "birthanddeath"}


def module_list(cfg):
    """(name, path) for user modules; vanilla game modules are hidden."""
    root = modules_folder_from_cfg(cfg)
    found = []
    if root and os.path.isdir(root):
        for name in sorted(os.listdir(root), key=str.lower):
            path = os.path.join(root, name)
            if name.lower() in VANILLA_MODULES:
                continue
            if os.path.isfile(os.path.join(path, "SubModule.xml")):
                found.append((name, path))
    return found, root


def module_armour_sets(module_path):
    """Armour set folders (project names) already inside the module."""
    sets = set()
    for base in ("Assets", "AssetSources"):
        folder = os.path.join(module_path, base)
        if os.path.isdir(folder):
            for name in os.listdir(folder):
                if os.path.isdir(os.path.join(folder, name)):
                    sets.add(name)
    return sorted(sets, key=str.lower)


def existing_module_items(self, context):
    found, root = module_list(self)
    if not found:
        return [("", "No modules found", "Choose the folder manually below")]
    return [(name, name, path) for name, path in found]


class BLConfig(bpy.types.PropertyGroup):
    ui_tab: bpy.props.EnumProperty(
        name="Workflow",
        items=[
            ('SETUP', "Setup", "Project paths, materials and automatic preparation", 'TOOL_SETTINGS', 0),
            ('WEIGHTS', "Weights", "Body reference and weight transfer", 'MOD_VERTEX_WEIGHT', 1),
            ('MORPHS', "Morphs", "Glove Morph generation and preview", 'SHAPEKEY_DATA', 2),
            ('OPTIMIZE', "Optimize", "Cloth data and LOD generation", 'MOD_DECIM', 3),
            ('EXPORT', "Export", "Templates and final manual export", 'EXPORT', 4),
        ],
        default='SETUP')
    project: bpy.props.StringProperty(name="Project", default="project",
                                      description="Short name used for folders, XML ids and the checklist")
    setup_tab: bpy.props.EnumProperty(
        name="Setup mode", default='NEW',
        items=[('NEW', "New module", "Create a new module and fill every path automatically"),
               ('EXISTING', "Existing module", "Add another armour set to a module that already exists")])
    existing_module: bpy.props.EnumProperty(name="Module", items=existing_module_items)
    existing_module_path: bpy.props.StringProperty(
        name="Module folder", subtype='DIR_PATH', default="",
        description="Optional: point at a module folder directly")
    existing_module_info: bpy.props.StringProperty(name="Module info", default="")
    show_paths: bpy.props.BoolProperty(name="Show paths", default=False,
                                       description="Show the folders that will receive this armour set")
    new_module_name: bpy.props.StringProperty(name="New module name", default="",
                                               description="Display name written to SubModule.xml")
    new_module_id: bpy.props.StringProperty(name="New module Id", default="",
                                             description="Folder and internal Id: letters, digits and underscore only")
    new_module_parent: bpy.props.StringProperty(name="Modules folder", subtype='DIR_PATH',
                                                 get=get_modules_folder, set=set_modules_folder,
                                                 description="Automatically detected Modules folder; you can choose another folder")
    mod_root: bpy.props.StringProperty(name="Mod Root", subtype='DIR_PATH', default="",
                                        description=".../Modules/<YourMod>; fills standard paths automatically",
                                        update=on_mod_root_changed)
    asset_folder: bpy.props.StringProperty(name="Assets Folder", default="",
                                           description="Sub-folder inside Assets (like on the docs site)")
    module_data: bpy.props.StringProperty(name="ModuleData", subtype='DIR_PATH', default="",
                                          description=".../Modules/<YourMod>/ModuleData (for XML checks)")
    export_root: bpy.props.StringProperty(name="Export Root", subtype='DIR_PATH', default="",
                                          description="FBX / textures / reports land here")
    kit_root: bpy.props.StringProperty(name="Modding Kit", subtype='DIR_PATH', default="",
                                       description="Bannerlord install folder containing bin/Win64_Shipping_wEditor")
    launch_editor_after_export: bpy.props.BoolProperty(
        name="Launch Editor after export", default=False,
        description="Open the Bannerlord Launcher after a successful export; choose Edit Mode in the Launcher")
    texture_root: bpy.props.StringProperty(name="Textures", subtype='DIR_PATH', default="",
                                           description="Folder with <material>_d/_s/_n")
    template_xml: bpy.props.StringProperty(
        name="Template XML", subtype='FILE_PATH', default="",
        description="Optional: empty means the templates that ship with the add-on")
    tpl_body: bpy.props.StringProperty(name="Body template id", default="")
    tpl_boots: bpy.props.StringProperty(name="Boots template id", default="")
    tpl_gloves: bpy.props.StringProperty(name="Gloves template id", default="")
    tpl_helmet: bpy.props.StringProperty(name="Helmet template id", default="")
    tpl_shoulder: bpy.props.StringProperty(name="Shoulder template id", default="")
    alpha_material_flags: bpy.props.BoolProperty(
        name="Alpha cutout flags", default=True,
        description="Write the Editor alpha profile for materials with alpha: "
                    "factor blend, alpha test 20, two sided, alpha_test and use_specular")
    export_incremental: bpy.props.BoolProperty(
        name="Only changed pieces", default=True,
        description="Re-export only the armour pieces whose mesh, weights, morphs or materials "
                    "changed since the last export; unchanged pieces keep their TPAC/RDC")
    export_cache_note: bpy.props.StringProperty(name="Export cache", default="")
    item_name_body: bpy.props.StringProperty(
        name="Body", default="", description="Name shown in game for the body armour; empty = automatic")
    item_name_boots: bpy.props.StringProperty(
        name="Boots", default="", description="Name shown in game for the boots; empty = automatic")
    item_name_gloves: bpy.props.StringProperty(
        name="Gloves", default="", description="Name shown in game for the gloves; empty = automatic")
    item_name_helmet: bpy.props.StringProperty(
        name="Helmet", default="", description="Name shown in game for the helmet; empty = automatic")
    item_name_shoulder: bpy.props.StringProperty(
        name="Shoulder", default="", description="Name shown in game for the shoulder; empty = automatic")
    export_progress: bpy.props.FloatProperty(name="Export progress", default=0.0, min=0.0, max=1.0,
                                             subtype='FACTOR')
    export_status: bpy.props.StringProperty(name="Export status", default="")
    write_xml: bpy.props.BoolProperty(name="Write XML into mod", default=True,
                                      description="Write the generated items into ModuleData/items.xml (a .bak is kept)")
    body_ref: bpy.props.PointerProperty(name="Body Reference", type=bpy.types.Object,
                                        poll=lambda self, obj: obj.type == 'MESH')
    hand_ref: bpy.props.PointerProperty(
        name="Hand Weights Source", type=bpy.types.Object,
        description="Mesh that carries the hand-rig weights (e.g. HandMRef_Rigged). "
                    "It is the SOURCE of the weights, not the mesh that receives the morphs",
        poll=lambda self, obj: obj.type == 'MESH')
    armature: bpy.props.PointerProperty(name="Armature", type=bpy.types.Object,
                                        poll=lambda self, obj: obj.type == 'ARMATURE')
    vert_mapping: bpy.props.EnumProperty(
        name="Vertex Mapping", default='POLYINTERP_NEAREST',
        items=[('NEAREST', "Nearest Vertex", ""),
               ('EDGE_NEAREST', "Nearest Edge", ""),
               ('POLY_NEAREST', "Nearest Face", ""),
               ('POLYINTERP_NEAREST', "Nearest Face Interpolated", "Default from the workflow"),
               ('POLYINTERP_VNORPROJ', "Projected Face Interpolated", "")])
    layers_src: bpy.props.EnumProperty(
        name="Source Layers", default='ALL',
        items=[('ALL', "All Layers", "Take every vertex group of the source"),
               ('ACTIVE', "Active Layer", ""),
               ('BONE_DEFORM', "Deform Pose Bones", "")])
    layers_dst: bpy.props.EnumProperty(
        name="Destination Matching", default='NAME',
        items=[('NAME', "By Name", "Match destination groups by name"),
               ('INDEX', "By Order", ""),
               ('ACTIVE', "Active Layer", "")])
    transfer_ray: bpy.props.FloatProperty(
        name="Ray distance", default=RAY_DISTANCE_DEFAULT, min=0.0, subtype='DISTANCE',
        description="Ray radius used by the transfer mesh data operator "
                    "(5 ft - the value used by the hand-made transfer)")
    piece_profile: bpy.props.EnumProperty(
        name="Piece profile", default='auto',
        description="Bone policy for the pieces. Auto detects helmet, shoulder type and cloak",
        items=[('auto', "Auto (detect per piece)", "Detect from name, materials, Col and geometry"),
               ('body', "Body", "Plain transfer"),
               ('gloves', "Gloves", "No restrictions"),
               ('boots', "Boots (legs x2)", "Leg groups smoothed twice"),
               ('helmet', "Helmet (100% head)", "Rigid bind to the head bone"),
               ('shoulder_1', "Shoulder 1: pauldrons", "No head/spine/pelvis/legs/twist1"),
               ('shoulder_2', "Shoulder 2: bicep + cloak",
                "No head/twist1; keeps spine, neck, clavicles, pelvis and legs; twist fill; legs x2"),
               ('shoulder_3', "Shoulder 3: long plates", "Same bones as shoulder 1"),
               ('cloak', "Cloak (legs x2)", "Spine + pelvis + legs, legs smoothed twice")])
    profile_remember: bpy.props.BoolProperty(
        name="Remember on object", default=True,
        description="Store the resolved profile on the mesh so the next run reuses it")
    profile_max_distance: bpy.props.FloatProperty(
        name="Max ray distance", default=0.0, min=0.0, max=1.0, subtype='DISTANCE',
        description="0 = use the profile value; otherwise transfer only from closer body points")
    twist_radius: bpy.props.FloatProperty(
        name="Twist radius", default=0.0, min=0.0, max=0.5, subtype='DISTANCE',
        description="0 = use the profile value; twist weights further than this are dropped")
    split_remove_source: bpy.props.BoolProperty(
        name="Remove cloak from source", default=False,
        description="Delete the cloak faces from the original piece after copying them")
    smooth_factor: bpy.props.FloatProperty(name="Smooth Factor", default=0.5, min=0.0, max=1.0)
    smooth_repeat: bpy.props.IntProperty(name="Smooth Iterations", default=1, min=1, max=50)
    limit_total: bpy.props.IntProperty(name="Max Influences", default=14, min=0, max=16,
                                       description="His finished pieces use up to 14 influences on the shoulder")
    normalize: bpy.props.BoolProperty(name="Normalise", default=True)
    clean_weights: bpy.props.BoolProperty(name="Clean tiny weights", default=True)
    clean_limit: bpy.props.FloatProperty(name="Clean Limit", default=0.0001, min=0.0, max=0.1)
    exclude_rx: bpy.props.StringProperty(name="Exclude regex", default=DEFAULT_EXCLUDE_RX)
    status: bpy.props.StringProperty(name="Status", default="")
    helper_folder: bpy.props.StringProperty(
        name="Helper modules folder", default="", subtype='DIR_PATH',
        description="Folder with bannerlord_tpac_sdk.py and the other helper modules "
                    "used by the direct export (empty = next to the add-on)")
    detect_info: bpy.props.StringProperty(name="Detection", default="")
    show_advanced: bpy.props.BoolProperty(
        name="Show advanced transfer settings", default=False,
        description="Normally leave the automatic transfer defaults unchanged")
    auto_setup: bpy.props.BoolProperty(name="Setup", default=True,
                                      description="Auto-detect body, armature, hand source and project settings")
    auto_weights: bpy.props.BoolProperty(name="Weightpaint", default=True,
                                        description="Transfer, smooth and normalise weights on eligible armour")
    auto_materials: bpy.props.BoolProperty(name="Materials", default=True,
                                          description="Apply Bannerlord material setup and texture links")
    auto_cloth: bpy.props.BoolProperty(name="Cloth", default=True,
                                      description="Add the Col vertex-color attribute to prepared meshes")
    auto_morphs: bpy.props.BoolProperty(name="Morphs", default=True,
                                       description="Bake morphs for detected glove meshes when a hand rig is available")
    auto_lods: bpy.props.BoolProperty(name="LODs", default=True,
                                     description="Generate LOD meshes after the selected preparation stages")
    auto_slim: bpy.props.BoolProperty(
        name="Slim body", default=True,
        description="Create the <body>_slim twin on the slim skeleton, with its own LODs")
    alpha_keywords: bpy.props.StringProperty(name="Alpha keywords", default=DEFAULT_ALPHA_KEYWORDS)
    twosided_keywords: bpy.props.StringProperty(name="Two-sided keywords", default=DEFAULT_TWOSIDED_KEYWORDS)
    alpha_from_pixels: bpy.props.BoolProperty(
        name="Detect alpha from pixels", default=True,
        description="Look at the diffuse alpha channel when the material name says nothing "
                    "(a fully opaque RGBA file does not count as transparent)")
    lod_count: bpy.props.IntProperty(name="LOD count", default=5, min=0, max=10)
    lod_base_ratio: bpy.props.FloatProperty(name="Base ratio", default=0.8, min=0.01, max=1.0)
    morph_count: bpy.props.IntProperty(name="Morph count", default=25, min=1, max=100)
    morph_preview_index: bpy.props.IntProperty(name="Preview", default=0, min=0, max=100,
                                               description="Morph shown at value 1 while previewing")
    morph_frame_offset: bpy.props.IntProperty(
        name="Skip frames", default=1, min=0,
        description="Frames skipped at the start of the hand action (frame 1 is usually the rest pose)")
    morph_transfer_weights: bpy.props.BoolProperty(
        name="Weight to hand rig first", default=True,
        description="Move the glove weights to the hand reference before baking (nothing is duplicated)")
    morph_reweight_body: bpy.props.BoolProperty(
        name="Return weights to body", default=True,
        description="After baking, transfer the weights back from the body reference and bind the human armature")
    morph_remove_bind_offset: bpy.props.BoolProperty(
        name="Remove bind offset", default=True,
        description="Anchor the shapes to the glove rest mesh instead of the hand rig bind pose")
    morph_replace: bpy.props.BoolProperty(name="Replace morph keys", default=True,
                                          description="Delete existing Morph_* keys before writing new ones")
    morph_delete_objects: bpy.props.BoolProperty(
        name="Delete Morph_* objects", default=True,
        description="Also remove leftover Morph_* meshes when deleting morphs")
    morph_only_named: bpy.props.BoolProperty(
        name="Only keys named Morph*", default=True,
        description="Leave other shape keys untouched when deleting morphs")
    log_text: bpy.props.StringProperty(name="Last run", default="")


class BL_OT_auto_prepare(bpy.types.Operator):
    """Run the complete non-export preparation pipeline for all eligible pieces."""
    bl_idname = "bl.auto_prepare"
    bl_label = "Magic Button"
    bl_description = "Run the selected preparation stages for all eligible pieces. Export remains manual."
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        global _ref_hide_suppressed
        cfg = context.scene.blcfg
        set_reference_visibility(cfg, False)
        saved = save_selection()
        stages = []
        warnings = []
        try:
            if not any((cfg.auto_setup, cfg.auto_weights, cfg.auto_materials,
                        cfg.auto_cloth, cfg.auto_morphs, cfg.auto_lods, cfg.auto_slim)):
                self.report({'WARNING'}, "Choose at least one AUTO PREPARE stage")
                return {'CANCELLED'}

            if cfg.auto_setup:
                _ref_hide_suppressed = True
                try:
                    result = bpy.ops.bl.autodetect()
                finally:
                    _ref_hide_suppressed = False
                if 'CANCELLED' in result:
                    self.report({'ERROR'}, "Auto setup could not find a usable body reference")
                    return {'CANCELLED'}
                stages.append("setup")

            requires_rig = cfg.auto_weights or cfg.auto_morphs
            if requires_rig and (cfg.body_ref is None or cfg.armature is None):
                self.report({'ERROR'}, "Set a body reference and armature, or enable Setup")
                return {'CANCELLED'}

            if cfg.auto_weights:
                result = run_weight_transfer(context, self, cfg)
                if 'CANCELLED' in result:
                    self.report({'ERROR'}, "Weight transfer was not completed")
                    return {'CANCELLED'}
                stages.append("weights")

            pieces = target_objects(cfg)
            if not pieces:
                if any((cfg.auto_weights, cfg.auto_materials, cfg.auto_cloth,
                        cfg.auto_lods, cfg.auto_slim)):
                    warnings.append("no eligible armour pieces")
            else:
                select_only(pieces, pieces[0])
                if cfg.auto_materials:
                    result = apply_materials(context, pieces, cfg, self)
                    if 'CANCELLED' in result:
                        warnings.append("materials")
                    else:
                        stages.append("materials")

                if cfg.auto_cloth:
                    cloth_added = sum(1 for obj in pieces if add_cloth_alpha(obj))
                    stages.append("cloth (%d)" % cloth_added)

                if cfg.auto_slim:
                    slim_bases = [obj for obj in pieces
                                  if is_body_armour(obj) and strip_lod(obj.name)[1] is None]
                    slim_done = 0
                    for base in slim_bases:
                        try:
                            info = make_slim_version(context, cfg, base, self)
                            slim_done += 1
                            if not info['shrunk']:
                                warnings.append("slim %s not narrower" % info['name'])
                        except SlimError as exc:
                            warnings.append("slim %s: %s" % (base.name, exc))
                    if slim_done:
                        stages.append("slim (%d)" % slim_done)
                    elif not slim_bases:
                        warnings.append("no _bod piece for the slim twin")

                if cfg.auto_lods:
                    lod_bases = [obj for obj in pieces if strip_lod(obj.name)[1] is None]
                    lod_made = 0
                    for base in lod_bases:
                        result = make_lods(context, base, cfg, self)
                        if 'CANCELLED' in result:
                            warnings.append("LODs for %s" % base.name)
                        else:
                            lod_made += 1
                    stages.append("LODs (%d)" % lod_made)
                if cfg.auto_morphs:
                    select_only([cfg.body_ref], cfg.body_ref)
                    body_armature = resolve_body_reference(cfg)[1]
                    glove_targets, morph_notes = morph_targets(context, cfg, body_armature)
                    for note in morph_notes:
                        self.report({'INFO'}, note)
                        warnings.extend(note.split(': ', 1)[-1:])
                    hand_ref, hand_armature = resolve_hand_reference(
                        cfg, body_armature, exclude_objects=glove_targets, body_ref=cfg.body_ref)
                    if glove_targets and hand_ref is not None and hand_armature is not None:
                        select_only(glove_targets, glove_targets[0])
                        result = make_morph_targets(context, cfg, self)
                        if 'CANCELLED' in result:
                            warnings.append("morphs")
                        else:
                            stages.append("morphs")
                    elif glove_targets:
                        warnings.append("morphs skipped (no hand rig)")
                    elif morph_notes:
                        stages.append("bracers (no morphs)")

        finally:
            restore_selection(saved)
            set_reference_visibility(cfg, True)

        message = "Auto preparation complete: " + ", ".join(stages)
        if warnings:
            message += " | skipped/failed: " + ", ".join(warnings)
            self.report({'WARNING'}, message)
        else:
            self.report({'INFO'}, message)
        log(message)
        return {'FINISHED'}


REFS_DIR = "refs"
REFS_FILE = "bannerlord_rigs.blend"
REFS_COLLECTION = "Bannerlord Reference Rigs"
REFS_BODY_MESH = "human Mesh ref"
REFS_BODY_ARM = "human_skeleton_notused"
REFS_HAND_MESH = "HandMRef_Rigged"
REFS_HAND_ARM = "Armature"


def refs_file_path():
    """Absolute path of the reference rigs shipped inside the package."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), REFS_DIR, REFS_FILE)


def apply_reference_pointers(cfg, body_mesh=None, body_armature=None, hand_mesh=None):
    """Store reference objects in the fields the panels and bake use."""
    if body_mesh is not None:
        for other in bpy.context.scene.objects:
            if other.type == 'MESH' and other.get('bl_body_ref'):
                other['bl_body_ref'] = False
        body_mesh['bl_body_ref'] = True
        cfg.body_ref = body_mesh
    if body_armature is not None:
        cfg.armature = body_armature
    if hand_mesh is not None:
        cfg.hand_ref = hand_mesh


def object_linked(obj):
    """True when the object is reachable from the current view layer."""
    if obj is None:
        return False
    try:
        return obj.name in bpy.context.view_layer.objects
    except Exception:
        return False


def refs_collection():
    """Bundled reference collection, linked to the scene."""
    collection = bpy.data.collections.get(REFS_COLLECTION)
    if collection is None:
        collection = bpy.data.collections.new(REFS_COLLECTION)
    if collection.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(collection)
    return collection


def relink_orphan_objects(names):
    """Link saved-but-unlinked reference objects instead of duplicating them."""
    collection = refs_collection()
    reused = []
    for name in names:
        existing = bpy.data.objects.get(name)
        if existing is None:
            continue
        if object_linked(existing):
            continue
        if not existing.users_collection:
            collection.objects.link(existing)
        reused.append(existing)
    return reused


def ensure_reference_rigs(cfg, operator=None):
    """Append the bundled human/hand rigs when the scene is missing them.

    Returns the number of objects appended. An existing manual setup is never
    replaced, and a missing file only warns so the manual pick workflow works.
    """
    if cfg.body_ref is not None and not (object_linked(cfg.body_ref) and object_linked(cfg.armature)):
        log("refs: body reference '%s' is not linked to the scene, reloading" % cfg.body_ref.name)
        cfg.body_ref = None
        cfg.armature = None
    if getattr(cfg, 'hand_ref', None) is not None and not object_linked(cfg.hand_ref):
        log("refs: hand reference '%s' is not linked to the scene, reloading" % cfg.hand_ref.name)
        cfg.hand_ref = None
    slim = find_slim_armature(cfg)
    have_body = cfg.body_ref is not None and cfg.armature is not None
    have_hand = getattr(cfg, 'hand_ref', None) is not None
    have_slim = slim is not None and object_linked(slim)
    hand_action = False
    hand_arm = cfg.hand_ref.find_armature() if have_hand else None
    if hand_arm is not None and hand_arm.animation_data and hand_arm.animation_data.action:
        hand_action = True
    if have_body and have_hand and have_slim and hand_action:
        return 0
    path = refs_file_path()
    if not os.path.isfile(path):
        message = "Reference rigs not found: %s" % path
        if operator is not None:
            operator.report({'WARNING'}, message)
        log("refs: " + message)
        return 0

    wanted = []
    if not have_body:
        wanted.extend((REFS_BODY_MESH, REFS_BODY_ARM))
    if not have_hand:
        wanted.extend((REFS_HAND_MESH, REFS_HAND_ARM))
    relink_orphan_objects((REFS_BODY_MESH, REFS_BODY_ARM, REFS_HAND_MESH, REFS_HAND_ARM))

    try:
        with bpy.data.libraries.load(path, link=False) as (data_from, data_to):
            names = [name for name in data_from.objects if name in wanted]
            if not have_slim:
                names.extend(name for name in data_from.objects
                             if 'slim' in name.lower() and name not in names)
            data_to.objects = names
            data_to.actions = list(data_from.actions)
    except Exception as exc:
        message = "Cannot read %s: %s" % (path, exc)
        if operator is not None:
            operator.report({'ERROR'}, message)
        log("refs: " + message)
        return 0

    appended = [ob for ob in data_to.objects if ob is not None]
    collection = refs_collection()
    for ob in appended:
        if not ob.users_collection:
            collection.objects.link(ob)

    actions = [action for action in data_to.actions if action is not None]
    hand_armature = None
    if getattr(cfg, 'hand_ref', None) is not None:
        hand_armature = cfg.hand_ref.find_armature()
    if hand_armature is None:
        hand_armature = bpy.data.objects.get(REFS_HAND_ARM)
    if hand_armature is not None and actions:
        try:
            if hand_armature.animation_data is None:
                hand_armature.animation_data_create()
            anim = hand_armature.animation_data
            if anim is not None and anim.action is None:
                anim.action = actions[0]
                slots = getattr(actions[0], "slots", None)
                if slots and len(slots) and hasattr(anim, "action_slot"):
                    anim.action_slot = slots[0]
                log("refs: hand action restored: %s" % actions[0].name)
        except Exception as exc:
            log("refs: action restore skipped: %s" % exc)

    if not appended and not relink_orphan_objects(wanted):
        # nothing loaded and nothing to relink: the manual workflow stays available
        return 0

    apply_reference_pointers(
        cfg,
        None if have_body else bpy.data.objects.get(REFS_BODY_MESH),
        None if have_body else bpy.data.objects.get(REFS_BODY_ARM),
        None if have_hand else bpy.data.objects.get(REFS_HAND_MESH),
    )
    names = ", ".join(ob.name for ob in appended)
    if operator is not None:
        operator.report({'INFO'}, "Reference rigs added: %s" % names)
    log("refs: appended %s" % names)
    return len(appended)


class BL_OT_autodetect(bpy.types.Operator):
    """Guess body reference, armature, texture folder and project name"""
    bl_idname = "bl.autodetect"
    bl_label = "Auto-detect setup"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        global _ref_hide_suppressed
        cfg = context.scene.blcfg
        set_reference_visibility(cfg, False)
        ensure_reference_rigs(cfg, self)
        meshes = [ob for ob in bpy.context.scene.objects if ob.type == 'MESH']
        body, armature, info = pick_body_and_armature(cfg)
        detect_info = ""
        if body is not None:
            cfg.body_ref = body
            cfg.armature = armature
            detect_info = "%s (bones %d/%d, body regions: %s)" % (
                body.name, info['overlap'], info['groups'], ", ".join(info['regions']))
            prefix = info.get('prefix') or ""
            if prefix and body.name.lower().startswith(prefix + "_"):
                detect_info += " - looks like a project piece, check it"
                self.report({'WARNING'},
                            "Auto-detect picked '%s', which looks like one of the pieces - "
                            "mark the real reference with 'Use active as body'" % body.name)
        else:
            detect_info = "no full-body weight source found"
        hand, hand_armature = pick_hand_reference(cfg, exclude_armature=armature)
        if hand is not None:
            cfg.hand_ref = hand
            if detect_info:
                detect_info += " | hand: %s" % hand.name
        piece_objects = []
        for ob in meshes:
            base, lod = strip_lod(ob.name)
            if lod is not None or ob == body or ob == armature:
                continue
            if excluded_object(ob, cfg) or not object_visible(ob):
                continue
            if piece_slot(ob.name):
                piece_objects.append(ob)
        if piece_objects and not (cfg.project or "").strip():
            largest = max(piece_objects, key=lambda item: len(item.data.vertices))
            cfg.project = mesh_set_name(largest) or largest.name
        if not (cfg.texture_root or "").strip():
            for img in bpy.data.images:
                path = image_file_path(img)
                if path:
                    cfg.texture_root = os.path.dirname(path)
                    break
        if cfg.texture_root and piece_objects:
            try:
                apply_materials(context, piece_objects, cfg, self)
                detect_info += " | textures applied to %d material set(s)" % len({
                    slot.material for ob in piece_objects for slot in ob.material_slots
                    if slot.material is not None})
            except Exception as exc:
                log("autodetect textures failed: %s" % exc)
        blend_dir = os.path.dirname(adir(bpy.data.filepath)) if bpy.data.filepath else ""
        if blend_dir and not cfg.export_root:
            cfg.export_root = blend_dir
        self.report({'INFO'}, "Detected: body=%s armature=%s project=%s" % (
            cfg.body_ref.name if cfg.body_ref else "-",
            cfg.armature.name if cfg.armature else "-", cfg.project))
        cfg.detect_info = detect_info
        if detect_info:
            log("autodetect: " + detect_info)
        if not _ref_hide_suppressed:
            set_reference_visibility(cfg, True)
        return {'FINISHED'}


class BL_OT_pick_body(bpy.types.Operator):
    """Use the active mesh as body reference"""
    bl_idname = "bl.pick_body"
    bl_label = "Use active as body"

    def execute(self, context):
        cfg = context.scene.blcfg
        obj = context.active_object
        if obj is None or obj.type != 'MESH':
            self.report({'ERROR'}, "Activate a mesh")
            return {'CANCELLED'}
        for other in bpy.context.scene.objects:
            if other.type == 'MESH' and other.get('bl_body_ref'):
                other['bl_body_ref'] = False
        obj['bl_body_ref'] = True
        cfg.body_ref = obj
        armature, matched = resolve_transfer_armature(obj, cfg)
        if armature is not None:
            cfg.armature = armature
        self.report({'INFO'}, "Body reference: %s" % obj.name)
        return {'FINISHED'}


class BL_OT_toggle_reference_visibility(bpy.types.Operator):
    """Show or hide the body, hand and slim reference rigs in the viewport"""
    bl_idname = "bl.toggle_reference_visibility"
    bl_label = "Show / Hide Reference Rigs"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        objects = reference_objects(cfg)
        if not objects:
            self.report({'WARNING'}, "No reference rigs in the scene yet")
            return {'CANCELLED'}
        hidden = all(ob.hide_get() for ob in objects)
        set_reference_visibility(cfg, not hidden)
        self.report({'INFO'}, "Reference rigs %s" % ("shown" if hidden else "hidden"))
        return {'FINISHED'}


class BL_OT_toggle_exclude(bpy.types.Operator):
    """Mark / unmark objects as reference so weights are not transferred to them"""
    bl_idname = "bl.toggle_exclude"
    bl_label = "Toggle exclude"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        count = 0
        for obj in context.selected_objects:
            obj['bl_exclude'] = not bool(obj.get('bl_exclude', False))
            count += 1
        self.report({'INFO'}, "Toggled %d object(s)" % count)
        return {'FINISHED'}


class BL_OT_transfer_weights(bpy.types.Operator):
    """Transfer weights body -> armour pieces, smooth once, limit and normalise"""
    bl_idname = "bl.transfer_weights"
    bl_label = "Transfer Weights to Pieces"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        return run_weight_transfer(context, self, context.scene.blcfg)


class BL_OT_clear_weights(bpy.types.Operator):
    """Remove every vertex group from the selected meshes or from all visible pieces"""
    bl_idname = "bl.clear_weights"
    bl_label = "Remove Weights"
    bl_options = {'REGISTER', 'UNDO'}

    scope: bpy.props.EnumProperty(
        name="Scope", default='SELECTED',
        items=[('SELECTED', "Selected", "Clear the selected meshes"),
               ('VISIBLE', "All visible", "Clear every visible armour piece")])

    def execute(self, context):
        cfg = context.scene.blcfg
        if self.scope == 'VISIBLE':
            if cfg.body_ref is None:
                self.report({'ERROR'},
                            "Set the body reference first so it is not cleared")
                return {'CANCELLED'}
            meshes = target_objects(cfg)
        else:
            meshes = [ob for ob in context.selected_objects if ob.type == 'MESH']
            meshes = [ob for ob in meshes
                      if ob is not cfg.body_ref and ob is not cfg.hand_ref]
        cleared = 0
        for obj in meshes:
            if obj.vertex_groups:
                clear_vertex_groups(obj)
                cleared += 1
        self.report({'INFO'}, "Removed weights from %d mesh(es)" % cleared)
        return {'FINISHED'}


class BL_OT_weight_missing(bpy.types.Operator):
    """Weight only the visible pieces that have no weights (for example boots after a partial run)"""
    bl_idname = "bl.weight_missing"
    bl_label = "Weight unweighted pieces"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        body = cfg.body_ref
        if body is None or body.type != 'MESH':
            self.report({'ERROR'}, "Pick a body reference mesh first")
            return {'CANCELLED'}
        armature, _matched = resolve_transfer_armature(body, cfg)
        if armature is None:
            self.report({'ERROR'}, "No armature found - pick it in the panel")
            return {'CANCELLED'}
        force_object_mode()
        saved = save_selection()
        fixed, failed = [], []
        try:
            for piece in target_objects(cfg):
                if vertex_stats(piece)['unweighted'] <= 0:
                    continue
                try:
                    ok, line = apply_piece_weights(cfg, self, piece, body, armature)
                    log(line)
                    fixed.append(piece.name)
                    if not ok:
                        failed.append(piece.name)
                except Exception as exc:
                    failed.append(piece.name)
                    log("weight %s failed: %s" % (piece.name, exc))
        finally:
            restore_selection(saved)
        if not fixed:
            self.report({'INFO'}, "Every visible piece already has weights")
            return {'FINISHED'}
        message = "Weighted %d piece(s): %s" % (len(fixed), ", ".join(fixed[:5]))
        if failed:
            self.report({'WARNING'}, message + " | check: " + ", ".join(failed[:5]))
        else:
            self.report({'INFO'}, message)
        return {'FINISHED'}


class BL_OT_split_cloak(bpy.types.Operator):
    """Copy the cloak-material faces into <piece>_clo so the cloak gets its own profile"""
    bl_idname = "bl.split_cloak"
    bl_label = "Split cloak (material -> *_clo)"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        obj = context.active_object
        if obj is None or obj.type != 'MESH':
            self.report({'ERROR'}, "Select the piece that has a cloak material")
            return {'CANCELLED'}
        return split_cloak(context, obj, cfg, self)


class BL_OT_smooth_selected(bpy.types.Operator):
    """Smooth all vertex groups of every selected mesh"""
    bl_idname = "bl.smooth_selected"
    bl_label = "Smooth Weights (selected)"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        meshes = [ob for ob in context.selected_objects if ob.type == 'MESH']
        if not meshes:
            self.report({'ERROR'}, "Select meshes")
            return {'CANCELLED'}
        for obj in meshes:
            smooth_one(obj, cfg)
        self.report({'INFO'}, "Smoothed %d mesh(es)" % len(meshes))
        return {'FINISHED'}


class BL_OT_finish_weights(bpy.types.Operator):
    """Limit influences, clean and normalise weights on selected meshes"""
    bl_idname = "bl.finish_weights"
    bl_label = "Limit / Clean / Normalise"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        meshes = [ob for ob in context.selected_objects if ob.type == 'MESH']
        if not meshes:
            self.report({'ERROR'}, "Select meshes")
            return {'CANCELLED'}
        for obj in meshes:
            postprocess_one(obj, cfg)
        self.report({'INFO'}, "Processed %d mesh(es)" % len(meshes))
        return {'FINISHED'}


class BL_OT_fix_bannerlord_weights(bpy.types.Operator):
    """Explicitly reduce selected armour meshes to four influences per vertex"""
    bl_idname = "bl.fix_bannerlord_weights"
    bl_label = "Fix Selected to 4 Influences"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        meshes = [ob for ob in context.selected_objects if ob.type == 'MESH']
        meshes = [ob for ob in meshes if ob is not cfg.body_ref and ob is not cfg.hand_ref]
        if not meshes:
            self.report({'ERROR'}, "Select armour mesh(es), not references")
            return {'CANCELLED'}
        changed = 0
        saved = save_selection()
        try:
            for obj in meshes:
                before = vertex_stats(obj)['max_influences']
                postprocess_one(obj, cfg, limit=4)
                if before > 4:
                    changed += 1
        finally:
            restore_selection(saved)
        self.report({'INFO'}, "Limited %d selected mesh(es) to 4 influences (%d changed)" %
                    (len(meshes), changed))
        return {'FINISHED'}


class BL_OT_delete_empty(bpy.types.Operator):
    """Remove vertex groups with no weights on selected meshes"""
    bl_idname = "bl.delete_empty"
    bl_label = "Delete Empty Vertex Groups"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        meshes = [ob for ob in context.selected_objects if ob.type == 'MESH']
        removed = 0
        for obj in meshes:
            removed += delete_empty_groups(obj)
        self.report({'INFO'}, "Removed %d empty group(s)" % removed)
        return {'FINISHED'}


class BL_OT_make_lods(bpy.types.Operator):
    """Duplicate the active mesh into LODs with the 0.8 / 0.4 / 0.2 / 0.1 / 0.05 decimate chain"""
    bl_idname = "bl.make_lods"
    bl_label = "Generate LODs"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        return make_lods(context, context.active_object, context.scene.blcfg, self)


class BL_OT_make_slim(bpy.types.Operator):
    """Duplicate the body armour, bake the slim skeleton, rebind it and build its LODs"""
    bl_idname = "bl.make_slim"
    bl_label = "Create Slim Version"
    bl_description = ("Duplicate the weight-painted body armour as <name>_slim, apply the "
                      "slim skeleton, rebind it to the human armature and move the hand "
                      "weights to foretwist1")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        base = context.active_object
        if base is not None and base.type == 'MESH':
            base_name, base_lod = strip_lod(base.name)
            if base_lod is not None and is_body_armour(base):
                base = bpy.data.objects.get(base_name) or base
        if not is_body_armour(base):
            base = next((ob for ob in context.selected_objects
                         if is_body_armour(ob) and strip_lod(ob.name)[1] is None), None)
        if base is None:
            self.report({'ERROR'}, "Select the weight-painted body armour (name ending in _bod)")
            return {'CANCELLED'}
        try:
            info = make_slim_version(context, cfg, base, self)
        except SlimError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        self.report({'INFO'}, "%s: %d verts, %d hand verts on foretwist1, %d LODs" % (
            info['name'], info['verts'], info['moved'], info['lods']))
        return {'FINISHED'}


class BL_OT_apply_textures(bpy.types.Operator):
    """Apply the texture folder to the materials of every visible piece"""
    bl_idname = "bl.apply_textures"
    bl_label = "Apply Textures"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        meshes = [ob for ob in list_meshes(visible_only=True)
                  if not excluded_object(ob, cfg) and piece_slot(ob.name)]
        if not meshes:
            self.report({'ERROR'}, "No armour pieces found")
            return {'CANCELLED'}
        if not (cfg.texture_root or "").strip():
            self.report({'WARNING'}, "Choose the texture folder first")
            return {'CANCELLED'}
        return apply_materials(context, meshes, cfg, self)


class BL_OT_apply_materials(bpy.types.Operator):
    """Build / repair Bannerlord preview materials and hook up _d/_s/_n textures"""
    bl_idname = "bl.apply_materials"
    bl_label = "Apply Bannerlord Materials"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        meshes = [ob for ob in context.selected_objects if ob.type == 'MESH']
        if not meshes:
            meshes = [ob for ob in list_meshes(visible_only=True) if not excluded_object(ob, context.scene.blcfg)]
        if not meshes:
            self.report({'ERROR'}, "Nothing to process")
            return {'CANCELLED'}
        return apply_materials(context, meshes, context.scene.blcfg, self)


def prepare_editor_import_units():
    """Editor uses its own settings; the platform layer writes them where possible."""
    ok, message = plat.set_editor_import_unit_meters()
    log("editor import units: %s" % message)
    return ok, message


class BL_OT_send_to_kit(bpy.types.Operator):
    """Export every visible armour set (mesh collection) into the module"""
    bl_idname = "bl.send_to_kit"
    bl_label = "Export directly to Bannerlord"
    bl_options = {'REGISTER'}

    def execute(self, context):
        cfg = context.scene.blcfg
        projects = scene_projects(cfg)
        if not projects:
            self.report({'ERROR'}, "No visible armour pieces found - put each set in its own collection")
            return {'CANCELLED'}
        failures = handoff_preflight(context, cfg)
        if failures:
            detail = failures[0]
            if len(detail) > 120:
                detail = detail[:117] + "..."
            if any("unweighted" in item for item in failures):
                self.report({'ERROR'},
                            "Handoff stopped - %s. Press 'Weight unweighted pieces' on the Weights tab "
                            "(or MAGIC BUTTON), then export again." % detail)
            else:
                self.report({'ERROR'}, "Handoff stopped - %s" % detail)
            log("Modding Kit handoff blocked:\n- " + "\n- ".join(failures))
            return {'CANCELLED'}
        modules_ok, modules_note = ensure_helper_modules(cfg)
        if not modules_ok:
            log("direct export skipped: %s" % modules_note)
        saved_project = cfg.project
        notes = []
        meshes_total = textures_total = materials_total = 0
        try:
            for index, (project, objects) in enumerate(projects):
                cfg.project = project
                set_export_progress(cfg, 0.05 + 0.9 * index / max(1, len(projects)),
                                    "Set '%s': exporting %d piece(s)..." % (project, len(objects)))
                info = self.export_project(context, cfg, objects, modules_ok)
                if info['result'] != {'FINISHED'}:
                    return info['result']
                meshes_total += info['meshes']
                textures_total += info['textures']
                materials_total += info['materials']
                notes.append("%s: %s" % (project, info['note']))
        finally:
            cfg.project = saved_project
        cfg.export_cache_note = "; ".join(note for note in notes if note)
        set_export_progress(cfg, 1.0, "Done: %d piece(s) in %d set(s)" % (meshes_total, len(projects)))
        self.report({'INFO'}, "%d meshes, %d textures, %d materials in %d set(s): TPAC/RDC ready, "
                              "no Editor scan required" % (meshes_total, textures_total,
                                                            materials_total, len(projects)))
        return {'FINISHED'}

    def export_project(self, context, cfg, objects, modules_ok=True):
        result = {'result': {'FINISHED'}, 'meshes': 0, 'textures': 0, 'materials': 0, 'note': ''}
        prepared, detail = ensure_editor_asset_folders(cfg)
        if not prepared:
            set_export_progress(cfg, 0.0, "Stopped: %s" % detail)
            self.report({'ERROR'}, detail)
            result['result'] = {'CANCELLED'}
            return result
        set_export_progress(cfg, 0.12, "Writing material placeholders...")
        if modules_ok:
            try:
                create_material_placeholders(cfg, objects)
            except Exception as exc:
                log("material placeholders failed: %s" % exc)
        set_export_progress(cfg, 0.18, "Exporting FBX, textures and items...")
        exported = run_export(context, cfg, self, objects)
        if exported != {'FINISHED'}:
            result['result'] = exported
            return result
        if not modules_ok:
            result['note'] = "FBX only (%s)" % modules_ok
            return result
        try:
            set_export_progress(cfg, 0.45, "Writing texture and material TPAC...")
            textures, materials, note = create_ready_texture_and_material_tpac(cfg)
            result['textures'], result['materials'] = textures, materials
            log('One-click TPAC (%s): %d textures, %d materials: %s' % (cfg.project, textures, materials, note))
            if 'PLACEHOLDER' in note:
                self.report({'WARNING'}, note)
            if not note.startswith('Texture TPAC/RDC and PBR material GUID links are ready'):
                self.report({'ERROR'}, note)
                result['result'] = {'CANCELLED'}
                return result
        except Exception as exc:
            self.report({'ERROR'}, 'TPAC preparation failed: %s' % exc)
            result['result'] = {'CANCELLED'}
            return result
        try:
            import bannerlord_blender_mesh
            set_export_progress(cfg, 0.66, "Checking which pieces changed...")
            groups = collect_groups(objects)
            state = load_export_state(cfg)
            changed, unchanged = {}, {}
            if getattr(cfg, "export_incremental", True):
                changed, unchanged = split_changed_groups(groups, state, cfg)
                if not changed:
                    note = "all %d piece(s) up to date" % len(unchanged)
                    cfg.export_cache_note = note
                    result['note'] = note
                    log("incremental export (%s): %s" % (cfg.project, note))
                    return result
                objects = [ob for base in sorted(changed) for ob in groups[base]["objects"]]
            else:
                changed = {base: piece_signature(groups[base], cfg, cfg.armature) for base in sorted(groups)}
            set_export_progress(cfg, 0.72, "Exporting %d changed piece(s) to TPAC/RDC..." % len(changed))
            mesh_results = bannerlord_blender_mesh.export_groups(cfg, objects, collect_groups)
            result['meshes'] = len(mesh_results)
            set_export_progress(cfg, 0.94, "Updating manifest...")
            if changed:
                assets = ""
                if adir(cfg.mod_root):
                    assets = os.path.join(adir(cfg.mod_root), "Assets", cfg.project or "project")
                pieces = state.setdefault("pieces", {})
                for base, signature in changed.items():
                    pieces[base] = {"sig": signature,
                                    "tpac": os.path.join(assets, base + "_geo.tpac") if assets else ""}
                save_export_state(cfg, state)
            note = "%d exported, %d up to date" % (len(changed), len(unchanged))
            result['note'] = note
            cfg.export_cache_note = note
            log("incremental export (%s): %s" % (cfg.project, note))
            manifest_path = os.path.join(adir(cfg.mod_root), 'AssetSources', cfg.project or 'project', 'manifest.json')
            with open(manifest_path, encoding='utf-8') as handle:
                manifest = json.load(handle)
            manifest['direct_mesh_export'] = [row[2] for row in mesh_results]
            manifest['pipeline'] = 'direct_tpac_rdc'
            with open(manifest_path, 'w', encoding='utf-8') as handle:
                json.dump(manifest, handle, indent=2, ensure_ascii=False)
        except Exception as exc:
            log('Direct mesh export failed: %s' % exc)
            self.report({'ERROR'}, 'Direct mesh export failed: %s. FBX backup kept.' % exc)
            result['result'] = {'CANCELLED'}
        return result


class BL_OT_clear_export_cache(bpy.types.Operator):
    """Forget the exported-piece fingerprints so the next export rewrites everything"""
    bl_idname = "bl.clear_export_cache"
    bl_label = "Clear Export Cache"
    bl_options = {'REGISTER'}

    def execute(self, context):
        cfg = context.scene.blcfg
        path = export_state_path(cfg)
        removed = False
        if path and os.path.isfile(path):
            try:
                os.remove(path)
                removed = True
            except OSError as exc:
                self.report({'ERROR'}, "Cannot remove %s: %s" % (path, exc))
                return {'CANCELLED'}
        cfg.export_cache_note = ""
        self.report({'INFO'}, "Export cache cleared" if removed else "No export cache to clear")
        return {'FINISHED'}


class BL_OT_open_game(bpy.types.Operator):
    """Open the Bannerlord launcher: tick the module, then press Play"""
    bl_idname = "bl.open_game"
    bl_label = "Open Game"
    bl_options = {'REGISTER'}

    def execute(self, context):
        started, message = launch_game(context.scene.blcfg)
        self.report({'INFO'} if started else {'ERROR'}, message)
        return {'FINISHED'} if started else {'CANCELLED'}


class BL_OT_open_editor(bpy.types.Operator):
    """Open the Modding Kit launcher: choose the module, then Edit Mode"""
    bl_idname = "bl.open_editor"
    bl_label = "Open Editor"
    bl_options = {'REGISTER'}

    def execute(self, context):
        started, message = launch_editor(context.scene.blcfg)
        self.report({'INFO'} if started else {'ERROR'}, message)
        return {'FINISHED'} if started else {'CANCELLED'}


class BL_OT_validate(bpy.types.Operator):
    """Check weights, textures, morphs and LODs for every mesh"""
    bl_idname = "bl.validate"
    bl_label = "Check Everything"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        return run_validate(context.scene.blcfg, self)


class BL_OT_add_cloth_alpha(bpy.types.Operator):
    """Add a white 'Col' vertex colour (alpha) for cloth simulation painting"""
    bl_idname = "bl.add_cloth_alpha"
    bl_label = "Add Cloth Vertex Alpha"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        meshes = [ob for ob in context.selected_objects if ob.type == 'MESH']
        if not meshes:
            self.report({'WARNING'}, "Select the cloth meshes first")
            return {'CANCELLED'}
        added = skipped = 0
        for obj in meshes:
            if add_cloth_alpha(obj):
                added += 1
            else:
                skipped += 1
        self.report({'INFO'}, "Added Col to %d mesh(es), already present on %d" % (added, skipped))
        return {'FINISHED'}


class BL_OT_strip_morphs(bpy.types.Operator):
    """Remove shape keys and the 'Col' colour attribute (clean mesh before import)"""
    bl_idname = "bl.strip_morphs"
    bl_label = "Remove Morphs / Vertex Col"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        keys = colors = 0
        for obj in [ob for ob in context.selected_objects if ob.type == 'MESH']:
            keys += remove_shape_keys(obj)
            colors += 1 if remove_color_attribute(obj) else 0
        self.report({'INFO'}, "Removed %d shape keys, %d colour attributes" % (keys, colors))
        return {'FINISHED'}


class BL_OT_make_morphs(bpy.types.Operator):
    """Bake the hand rig animation into shape keys on every *_glove mesh"""
    bl_idname = "bl.make_morphs"
    bl_label = "Make Morphs"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        return make_morph_targets(context, cfg, self)


class BL_OT_delete_morphs(bpy.types.Operator):
    """Delete Morph_* shape keys from the selected meshes (and leftover Morph_* objects)"""
    bl_idname = "bl.delete_morphs"
    bl_label = "Delete Morphs"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        objects = [ob for ob in context.selected_objects if ob.type == 'MESH']
        if not objects and context.active_object is not None:
            objects = [context.active_object]
        if not objects:
            self.report({'ERROR'}, "Select the mesh(es) with morphs")
            return {'CANCELLED'}
        return delete_morphs(context, objects, self, cfg)


class BL_OT_pick_hand(bpy.types.Operator):
    """Use the active mesh as the hand reference for morph baking"""
    bl_idname = "bl.pick_hand"
    bl_label = "Use active as hand ref"

    def execute(self, context):
        cfg = context.scene.blcfg
        obj = context.active_object
        if obj is None or obj.type != 'MESH':
            self.report({'ERROR'}, "Activate the hand reference mesh")
            return {'CANCELLED'}
        cfg.hand_ref = obj
        armature = armature_of(obj, cfg)
        if armature is not None:
            bounds = action_frame_range(armature)
            self.report({'INFO'}, "Hand reference: %s (rig %s, frames %s)" % (
                obj.name, armature.name, bounds))
        return {'FINISHED'}


class BL_OT_preview_play(bpy.types.Operator):
    """Play all morphs one by one in the viewport (shows what was baked)"""
    bl_idname = "bl.preview_play"
    bl_label = "Play morphs"

    def execute(self, context):
        cfg = context.scene.blcfg
        total = start_morph_playback(context, cfg)
        if not total:
            self.report({'ERROR'}, "No Morph_* keys here - run Make 25 Morphs first")
            return {'CANCELLED'}
        self.report({'INFO'}, "Playing %d morphs, press Stop to finish" % total)
        return {'FINISHED'}


class BL_OT_preview_stop(bpy.types.Operator):
    """Stop the morph playback and reset all values to 0"""
    bl_idname = "bl.preview_stop"
    bl_label = "Stop morphs"

    def execute(self, context):
        stop_morph_playback(reset=True)
        self.report({'INFO'}, "Playback stopped, morph values reset")
        return {'FINISHED'}


class BL_OT_preview_next(bpy.types.Operator):
    """Show the next morph (value 1, all others 0)"""
    bl_idname = "bl.preview_next"
    bl_label = "Next morph"

    def execute(self, context):
        cfg = context.scene.blcfg
        target = cfg.morph_preview_index + 1
        shown, total = preview_morph(context, cfg, target)
        if total and target > total:
            shown, total = preview_morph(context, cfg, 1)
        cfg.morph_preview_index = shown or 1
        self.report({'INFO'}, "Morph %d of %d shown at value 1" % (shown, total))
        return {'FINISHED'}


class BL_OT_preview_prev(bpy.types.Operator):
    """Show the previous morph (value 1, all others 0)"""
    bl_idname = "bl.preview_prev"
    bl_label = "Previous morph"

    def execute(self, context):
        cfg = context.scene.blcfg
        target = cfg.morph_preview_index - 1
        shown, total = preview_morph(context, cfg, target)
        if total and target < 1:
            shown, total = preview_morph(context, cfg, total)
        cfg.morph_preview_index = shown or 1
        self.report({'INFO'}, "Morph %d of %d shown at value 1" % (shown, total))
        return {'FINISHED'}


class BL_OT_preview_reset(bpy.types.Operator):
    """Set every morph back to value 0"""
    bl_idname = "bl.preview_reset"
    bl_label = "Reset morph preview"

    def execute(self, context):
        cfg = context.scene.blcfg
        count = reset_morph_preview(context, cfg)
        cfg.morph_preview_index = 1
        self.report({'INFO'}, "Morph values reset on %d mesh(es)" % count)
        return {'FINISHED'}


class BL_OT_check_morphs(bpy.types.Operator):
    """Measure every morph (displacement, duplicates) and write a report"""
    bl_idname = "bl.check_morphs"
    bl_label = "Check Morphs"

    def execute(self, context):
        cfg = context.scene.blcfg
        objects = [ob for ob in preview_morph_targets(context, cfg) if morph_keys(ob)]
        if not objects:
            self.report({'ERROR'}, "No Morph_* keys on the selected/active meshes")
            return {'CANCELLED'}
        lines = []
        for obj in objects:
            lines.extend(morph_report_lines(obj))
        text = "\n".join(lines)
        cfg.log_text = text
        paths = write_report_files(cfg, objects, "morph_report.txt", text + "\n")
        if paths:
            self.report({'INFO'}, "Morph report: %s" % paths[0])
        log("\n" + text)
        self.report({'INFO'}, "Checked %d mesh(es)" % len(objects))
        return {'FINISHED'}


class BL_OT_clear_hand(bpy.types.Operator):
    """Forget the hand source and let auto-detection pick it again"""
    bl_idname = "bl.clear_hand"
    bl_label = "Auto hand source"

    def execute(self, context):
        cfg = context.scene.blcfg
        cfg.hand_ref = None
        body, body_armature = resolve_body_reference(cfg)
        hand, hand_armature = resolve_hand_reference(cfg, body_armature, body_ref=body)
        if hand is None:
            self.report({'WARNING'}, "No hand mesh found automatically - pick it manually")
            return {'CANCELLED'}
        self.report({'INFO'}, "Hand source: %s (rig %s)" % (
            hand.name, hand_armature.name if hand_armature else "-"))
        return {'FINISHED'}


class BL_OT_join_morphs(bpy.types.Operator):
    """Join selected morph meshes into the active mesh as shape keys"""
    bl_idname = "bl.join_morphs"
    bl_label = "Apply Morphs as Shape Keys"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        cfg = context.scene.blcfg
        target = context.active_object
        return join_morphs(context, target, list(context.selected_objects), self)


class BL_OT_rename_by_material(bpy.types.Operator):
    """Rename selected meshes to their first material name"""
    bl_idname = "bl.rename_by_material"
    bl_label = "Rename by Material"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        count = 0
        for obj in [ob for ob in context.selected_objects if ob.type == 'MESH']:
            if obj.material_slots and obj.material_slots[0].material:
                obj.name = obj.material_slots[0].material.name
                count += 1
        self.report({'INFO'}, "Renamed %d object(s)" % count)
        return {'FINISHED'}


class BL_OT_open_export(bpy.types.Operator):
    """Open the export folder in the file browser"""
    bl_idname = "bl.open_export"
    bl_label = "Open Export Folder"

    def execute(self, context):
        cfg = context.scene.blcfg
        path = os.path.join(resolve_export_root(cfg), cfg.project or "project")
        ensure_dir(path)
        try:
            bpy.ops.wm.path_open(filepath=path)
        except RuntimeError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class BL_OT_batch_shrinkwrap(bpy.types.Operator):
    """Add Shrinkwrap to every *_low mesh targeting its *_high partner"""
    bl_idname = "bl.batch_shrinkwrap"
    bl_label = "Batch Shrinkwrap (_low -> _high)"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        pairs = build_high_low_pairs(context.scene)
        if not pairs:
            self.report({'WARNING'}, "No _low/_high pairs found")
            return {'CANCELLED'}
        applied = 0
        for low_obj, high_obj, _ in pairs:
            if any(m.type == 'SHRINKWRAP' for m in low_obj.modifiers):
                continue
            mod = low_obj.modifiers.new("AutoShrinkwrap", 'SHRINKWRAP')
            mod.target = high_obj
            mod.wrap_method = 'NEAREST_SURFACEPOINT'
            mod.wrap_mode = 'ON_SURFACE'
            applied += 1
        self.report({'INFO'}, "Shrinkwrap on %d pair(s)" % applied)
        return {'FINISHED'}


class BL_OT_create_module(bpy.types.Operator):
    """Create a new empty Bannerlord module from the verified Editor template"""
    bl_idname = "bl.create_module"
    bl_label = "Create New Bannerlord Module"
    bl_options = {'REGISTER'}

    def execute(self, context):
        cfg = context.scene.blcfg
        parent = adir(cfg.new_module_parent)
        module_id = (cfg.new_module_id or '').strip()
        module_name = (cfg.new_module_name or module_id).strip()
        if not parent or not os.path.isdir(parent):
            self.report({'ERROR'}, "Choose an existing Bannerlord Modules folder")
            return {'CANCELLED'}
        if os.path.basename(parent).lower() != 'modules':
            self.report({'ERROR'}, "Choose the folder named Modules, not a module folder")
            return {'CANCELLED'}
        if not re.match(r'^[A-Za-z][A-Za-z0-9_]*$', module_id):
            self.report({'ERROR'}, "Module Id: start with a letter; use letters, digits, underscore")
            return {'CANCELLED'}
        target = os.path.join(parent, module_id)
        if os.path.exists(target):
            self.report({'ERROR'}, "Stopped: module folder already exists; nothing was changed")
            return {'CANCELLED'}
        try:
            module_data = os.path.join(target, 'ModuleData')
            asset_sources = os.path.join(target, 'AssetSources')
            os.makedirs(module_data)
            for base in ('Assets', 'AssetSources', 'EmAssetPackages'):
                os.makedirs(os.path.join(target, base), exist_ok=True)
            versions = {dependency: _installed_module_version(parent, dependency)
                        for dependency in ('Native', 'SandBoxCore', 'Sandbox', 'CustomBattle', 'StoryMode')}
            with open(os.path.join(target, 'SubModule.xml'), 'w', encoding='utf-8', newline='\n') as handle:
                handle.write(_module_submodule_xml(module_id, module_name, versions))
            for filename, content in _MODULE_DATA_TEMPLATES.items():
                with open(os.path.join(module_data, filename), 'w', encoding='utf-8', newline='\n') as handle:
                    handle.write(content)
            with open(os.path.join(module_data, 'project.mbproj'), 'w', encoding='utf-8', newline='\n') as handle:
                handle.write(_module_project_xml())
        except Exception as exc:
            if os.path.isdir(target):
                shutil.rmtree(target)
            self.report({'ERROR'}, "Could not create module: %s" % exc)
            return {'CANCELLED'}
        cfg.mod_root = target
        cfg.module_data = module_data
        cfg.export_root = asset_sources
        if not cfg.kit_root:
            cfg.kit_root = os.path.dirname(parent)
        self.report({'INFO'}, "Created %s — enable it in Launcher, restart Editor, then check Resource Browser" % module_id)
        return {'FINISHED'}


class BL_OT_use_existing_module(bpy.types.Operator):
    """Keep an existing module and add this armour set to it"""
    bl_idname = "bl.use_existing_module"
    bl_label = "Use This Module"
    bl_options = {'REGISTER'}

    def execute(self, context):
        cfg = context.scene.blcfg
        path = adir(cfg.existing_module_path)
        picked = (cfg.existing_module or "").strip()
        if not path and picked:
            for name, module_path in module_list(cfg)[0]:
                if name == picked:
                    path = module_path
                    break
        if not path or not os.path.isfile(os.path.join(path, "SubModule.xml")):
            self.report({'ERROR'}, "Pick a module folder that contains SubModule.xml")
            return {'CANCELLED'}
        project = (cfg.project or "").strip()
        cfg.mod_root = path
        cfg.module_data = os.path.join(path, "ModuleData")
        cfg.export_root = os.path.join(path, "AssetSources")
        try:
            os.makedirs(cfg.module_data, exist_ok=True)
        except OSError as exc:
            self.report({'ERROR'}, "Cannot create ModuleData: %s" % exc)
            return {'CANCELLED'}
        sets = module_armour_sets(path)
        others = [name for name in sets if name != project]
        if others:
            cfg.existing_module_info = "Already in this module: " + ", ".join(others)
        else:
            cfg.existing_module_info = "No armour sets yet: collection names become folders"
        self.report({'INFO'}, "Module %s is ready; each mesh collection becomes its own folder" % (
            os.path.basename(path)))
        return {'FINISHED'}


class BL_OT_prepare_module_assets(bpy.types.Operator):
    """Create the safe Editor asset folders for the selected module"""
    bl_idname = "bl.prepare_module_assets"
    bl_label = "Prepare Editor Asset Folders"
    bl_options = {'REGISTER'}

    def execute(self, context):
        cfg = context.scene.blcfg
        mod_root = adir(cfg.mod_root)
        if not mod_root or not os.path.isfile(os.path.join(mod_root, 'SubModule.xml')):
            self.report({'ERROR'}, "Choose an existing module with SubModule.xml first")
            return {'CANCELLED'}
        folder = (cfg.asset_folder or cfg.project or 'project').strip()
        if not re.match(r'^[A-Za-z0-9_.-]+$', folder):
            self.report({'ERROR'}, "Asset folder: use letters, digits, dot, dash or underscore")
            return {'CANCELLED'}
        try:
            for base in ('AssetSources', 'Assets', 'EmAssetPackages'):
                os.makedirs(os.path.join(mod_root, base, folder), exist_ok=True)
        except OSError as exc:
            self.report({'ERROR'}, "Could not prepare asset folders: %s" % exc)
            return {'CANCELLED'}
        cfg.asset_folder = folder
        cfg.export_root = os.path.join(mod_root, 'AssetSources')
        self.report({'INFO'}, "Prepared Assets, AssetSources and EmAssetPackages / %s; export target updated" % folder)
        return {'FINISHED'}


class BL_OT_open_module_folder(bpy.types.Operator):
    """Open the selected module folder in the system file manager"""
    bl_idname = "bl.open_module_folder"
    bl_label = "Open Module Folder"

    def execute(self, context):
        mod_root = adir(context.scene.blcfg.mod_root)
        if not mod_root or not os.path.isdir(mod_root):
            self.report({'ERROR'}, "Choose an existing Mod Root first")
            return {'CANCELLED'}
        if not plat.open_path(mod_root):
            self.report({'ERROR'}, "Could not open the module folder in the file manager")
            return {'CANCELLED'}
        return {'FINISHED'}


class BL_OT_open_project_sources(bpy.types.Operator):
    """Open this project's AssetSources folder in the system file manager"""
    bl_idname = "bl.open_project_sources"
    bl_label = "Open Project Sources"

    def execute(self, context):
        cfg = context.scene.blcfg
        mod_root = adir(cfg.mod_root)
        project = (cfg.project or 'project').strip()
        if not mod_root or not project:
            self.report({'ERROR'}, "Choose Mod Root and Project first")
            return {'CANCELLED'}
        source_dir = os.path.join(mod_root, 'AssetSources', project)
        if not os.path.isdir(source_dir):
            self.report({'ERROR'}, "Project source folder is missing — use Prepare Editor Asset Folders")
            return {'CANCELLED'}
        if not plat.open_path(source_dir):
            self.report({'ERROR'}, "Could not open the project folder in the file manager")
            return {'CANCELLED'}
        return {'FINISHED'}


class BL_OT_validate_editor_module(bpy.types.Operator):
    """Validate the selected module's safe Editor folder skeleton"""
    bl_idname = "bl.validate_editor_module"
    bl_label = "Check Editor Module Structure"
    bl_options = {'REGISTER'}

    def execute(self, context):
        cfg = context.scene.blcfg
        mod_root = adir(cfg.mod_root)
        folder = (cfg.asset_folder or cfg.project or 'project').strip()
        if not mod_root or not os.path.isfile(os.path.join(mod_root, 'SubModule.xml')):
            self.report({'ERROR'}, "Choose an existing module with SubModule.xml first")
            return {'CANCELLED'}
        missing = [base for base in ('Assets', 'AssetSources', 'EmAssetPackages')
                   if not os.path.isdir(os.path.join(mod_root, base, folder))]
        if missing:
            self.report({'WARNING'}, "Missing: %s / %s — use Prepare Editor Asset Folders" % (', '.join(missing), folder))
            return {'CANCELLED'}
        try:
            with open(os.path.join(mod_root, 'SubModule.xml'), 'r', encoding='utf-8') as handle:
                xml = handle.read()
        except OSError as exc:
            self.report({'ERROR'}, "Could not read SubModule.xml: %s" % exc)
            return {'CANCELLED'}
        required = ('<Id value=', '<Version value=', '<SingleplayerModule value="true"',
                    '<ModuleType value="Community"', '<Official value="false"')
        absent = [mark for mark in required if mark not in xml]
        if absent:
            self.report({'WARNING'}, "Folders are ready, but SubModule.xml uses an older template")
            return {'CANCELLED'}
        actual_export = adir(cfg.export_root)
        expected_export = os.path.normcase(os.path.normpath(os.path.join(mod_root, 'AssetSources')))
        if actual_export and os.path.normcase(os.path.normpath(actual_export)) != expected_export:
            self.report({'WARNING'}, "Export path points to another folder — use Prepare Editor Asset Folders")
            return {'CANCELLED'}
        self.report({'INFO'}, "Editor folder structure and export target are ready for %s; enable module in Launcher and restart Editor" % folder)
        return {'FINISHED'}


def ui_gap(layout, factor=0.55):
    """Consistent breathing room between visual UI groups."""
    layout.separator(factor=factor)


def draw_project_block(layout, context):
    cfg = context.scene.blcfg
    project_box = layout.box()
    project_box.label(text="PROJECT", icon='FILE_FOLDER')
    tabs = project_box.row(align=True)
    tabs.prop(cfg, "setup_tab", expand=True)

    detected = [name for name, _objects in scene_projects(cfg)]
    if detected:
        project_box.label(text="Armour sets (collections): " + ", ".join(detected[:3]) +
                               ("..." if len(detected) > 3 else ""), icon='FILE_FOLDER')
    else:
        project_box.label(text="Put each armour set in its own collection", icon='INFO')

    if cfg.setup_tab == 'NEW':
        body = project_box.column(align=True)
        body.label(text="Create a new module and fill every path automatically.", icon='INFO')
        body.prop(cfg, "new_module_parent")
        body.prop(cfg, "new_module_name")
        body.prop(cfg, "new_module_id")
        row = body.row()
        row.scale_y = 1.3
        row.operator("bl.create_module", text="CREATE MODULE", icon='NEWFOLDER')
    else:
        body = project_box.column(align=True)
        body.label(text="Add this armour set to a module that already exists.", icon='INFO')
        found, root = module_list(cfg)
        if found:
            body.prop(cfg, "existing_module", text="Module")
        else:
            body.alert = True
            body.label(text="No modules with SubModule.xml found", icon='ERROR')
            if root:
                body.label(text=root)
        body.prop(cfg, "existing_module_path", text="...or folder")
        row = body.row()
        row.scale_y = 1.3
        row.operator("bl.use_existing_module", text="USE THIS MODULE", icon='CHECKMARK')
        if cfg.existing_module_info:
            body.label(text=cfg.existing_module_info, icon='INFO')
        current = adir(cfg.mod_root)
        if current and os.path.isfile(os.path.join(current, "SubModule.xml")):
            body.label(text="Current module: %s" % os.path.basename(current), icon='FILE_FOLDER')

    paths = project_box.box()
    paths.prop(cfg, "show_paths", text="Paths", icon='FILE_FOLDER')
    if cfg.show_paths:
        column = paths.column(align=True)
        column.prop(cfg, "mod_root")
        column.prop(cfg, "asset_folder")
        column.prop(cfg, "module_data")
        column.prop(cfg, "export_root")
        column.prop(cfg, "kit_root")


def draw_textures_block(layout, context):
    cfg = context.scene.blcfg
    textures_box = layout.box()
    textures_box.label(text="TEXTURES", icon='TEXTURE')
    textures_box.prop(cfg, "texture_root", text="Folder")
    row = textures_box.row(align=True)
    row.operator("bl.apply_textures", text="APPLY TEXTURES", icon='TEXTURE')
    textures_box.label(text="Optional: use when textures are not already linked in the .blend.", icon='INFO')


def draw_management_block(layout, context):
    cfg = context.scene.blcfg
    manage = layout.box()
    manage.label(text="MODULE FOLDER MANAGEMENT", icon='FILE_FOLDER')
    manage.label(text="Prepare the Editor's required asset roots for this module.", icon='INFO')
    manage.prop(cfg, "asset_folder")
    manage_row = manage.row(align=True)
    manage_row.label(text="Folders are prepared automatically when exporting.", icon='INFO')
    manage_row.operator("bl.validate_editor_module", icon='CHECKMARK')
    manage_row.operator("bl.open_project_sources", icon='FILEBROWSER')
    manage_row.operator("bl.open_module_folder", icon='FILE_FOLDER')


class BL_PT_main(bpy.types.Panel):
    bl_label = "Bannerlord Bridge"
    bl_idname = "BL_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bannerlord"

    def draw(self, context):
        cfg = context.scene.blcfg
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False

        version_now = tuple(bpy.app.version[:3])
        if version_now < MIN_BLENDER:
            warn = layout.row()
            warn.alert = True
            warn.label(text="Blender %d.%d or newer is required" % MIN_BLENDER[:2], icon='ERROR')
        elif not plat.WINDOWS:
            note = layout.row()
            note.label(text="Running on %s: launching the game uses Steam" % (
                "macOS" if plat.MACOS else "Linux"), icon='INFO')

        tabs = layout.row(align=True)
        tabs.scale_y = 1.25
        tabs.prop(cfg, "ui_tab", expand=True)
        ui_gap(layout, 0.35)

        if cfg.ui_tab == 'SETUP':
            draw_project_block(layout, context)
            ui_gap(layout)
            auto_box = layout.box()
            title = auto_box.row()
            title.alert = True
            title.label(text="AUTO PREPARE", icon='TOOL_SETTINGS')
            auto_box.label(text="Choose stages, then prepare the asset in one click.", icon='INFO')
            auto_box.label(text="No rig? Bundled reference rigs are added automatically.", icon='ARMATURE_DATA')

            stages = auto_box.grid_flow(columns=2, even_columns=True, even_rows=True, align=True)
            stages.prop(cfg, "auto_setup")
            stages.prop(cfg, "auto_weights")
            stages.prop(cfg, "auto_materials")
            stages.prop(cfg, "auto_cloth")
            stages.prop(cfg, "auto_morphs")
            stages.prop(cfg, "auto_lods")
            stages.prop(cfg, "auto_slim")

            run = auto_box.row()
            run.scale_y = 2.4
            run.operator("bl.auto_prepare", text="MAGIC BUTTON", icon='PLAY')
            auto_box.label(text="Export remains manual.", icon='EXPORT')

            ui_gap(layout)
            row = layout.row(align=True)
            row.operator("bl.autodetect", icon='AUTO')
            row.operator("bl.validate", text="Check", icon='CHECKMARK')
            ui_gap(layout)
            draw_textures_block(layout, context)
            ui_gap(layout)
            draw_management_block(layout, context)
            ui_gap(layout, 0.35)
            layout.label(text="Bannerlord Bridge v%d.%d.%d" % bl_info["version"], icon='BLENDER')
        elif cfg.ui_tab == 'WEIGHTS':
            BL_PT_weights.draw(self, context)
        elif cfg.ui_tab == 'MORPHS':
            BL_PT_morphs.draw(self, context)
        elif cfg.ui_tab == 'OPTIMIZE':
            BL_PT_cloth.draw(self, context)
            ui_gap(layout)
            BL_PT_lods.draw(self, context)
        elif cfg.ui_tab == 'EXPORT':
            BL_PT_export.draw(self, context)


class BL_PT_project(bpy.types.Panel):
    bl_label = "Project"
    bl_idname = "BL_PT_project"
    bl_parent_id = "BL_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bannerlord"
    bl_order = 1

    @classmethod
    def poll(cls, context):
        return False

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        draw_textures_block(layout, context)
        ui_gap(layout)
        draw_management_block(layout, context)


class BL_PT_weights(bpy.types.Panel):
    bl_label = "1 . Weights"
    bl_idname = "BL_PT_weights"
    bl_parent_id = "BL_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bannerlord"
    bl_order = 2

    @classmethod
    def poll(cls, context):
        return False

    def draw(self, context):
        cfg = context.scene.blcfg
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        source = layout.box()
        source.label(text="SOURCE", icon='MESH_DATA')
        row = source.row(align=True)
        row.prop(cfg, "body_ref", text="Body reference")
        row.operator("bl.pick_body", text="", icon='EYEDROPPER')
        source.prop(cfg, "armature", text="Armature", icon='ARMATURE_DATA')
        source.operator("bl.toggle_reference_visibility", text="Show / hide reference rigs",
                        icon='HIDE_OFF')
        if cfg.body_ref is None or cfg.armature is None:
            source.label(text="Set body reference and armature first", icon='ERROR')

        ui_gap(layout)
        advanced = layout.box()
        advanced.prop(cfg, "show_advanced", text="Advanced transfer options", icon='PREFERENCES')
        if cfg.show_advanced:
            adv = advanced.box()
            adv.prop(cfg, "transfer_ray")
            adv.prop(cfg, "vert_mapping")
            row = adv.row(align=True)
            row.prop(cfg, "layers_src")
            row.prop(cfg, "layers_dst")
        ready = cfg.body_ref is not None and cfg.armature is not None
        ui_gap(layout)
        action = layout.row(align=True)
        action.enabled = ready
        action.scale_y = 2.0
        action.operator("bl.transfer_weights", text="TRANSFER WEIGHTS", icon='MOD_VERTEX_WEIGHT')
        missing = layout.row(align=True)
        missing.enabled = ready
        missing.operator("bl.weight_missing", text="Weight unweighted pieces", icon='ARMATURE_DATA')

        ui_gap(layout)
        slim = layout.box()
        slim.label(text="SLIM BODY (body armour only)", icon='MOD_SHRINKWRAP')
        slim.label(text="Duplicates the body as <name>_slim and builds its LODs.", icon='INFO')
        make_slim = slim.row()
        make_slim.scale_y = 1.4
        make_slim.enabled = ready
        make_slim.operator("bl.make_slim", text="CREATE SLIM VERSION", icon='DUPLICATE')

        ui_gap(layout)
        remove = layout.box()
        remove.label(text="REMOVE WEIGHTS", icon='TRASH')
        row = remove.row(align=True)
        row.operator("bl.clear_weights", text="Selected", icon='X').scope = 'SELECTED'
        row.operator("bl.clear_weights", text="All visible", icon='X').scope = 'VISIBLE'


class BL_PT_materials(bpy.types.Panel):
    bl_label = "Materials (hidden)"
    bl_idname = "BL_PT_materials"
    bl_parent_id = "BL_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bannerlord"
    bl_options = {'HIDE_HEADER'}
    poll = classmethod(lambda cls, context: False)

    def draw(self, context):
        cfg = context.scene.blcfg
        layout = self.layout
        col = layout.column(align=True)
        col.prop(cfg, "alpha_keywords")
        col.prop(cfg, "twosided_keywords")
        col.prop(cfg, "alpha_from_pixels")
        layout.operator("bl.apply_materials", icon='MATERIAL')
        layout.operator("bl.rename_by_material", icon='SORTALPHA')
        layout.operator("bl.open_export", text="Open Export Folder", icon='FILE_FOLDER')


class BL_PT_lods(bpy.types.Panel):
    bl_label = "4 . LODs"
    bl_idname = "BL_PT_lods"
    bl_parent_id = "BL_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bannerlord"
    bl_order = 5
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return False

    def draw(self, context):
        cfg = context.scene.blcfg
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        settings = layout.box()
        settings.label(text="LOD SETTINGS", icon='MOD_DECIM')
        row = settings.row(align=True)
        row.prop(cfg, "lod_count")
        row.prop(cfg, "lod_base_ratio")
        settings.label(text="Names: <mesh>_lod1, _lod2…  Gloves use Morphs, not LODs.", icon='INFO')

        ui_gap(layout)
        action = layout.row()
        action.scale_y = 1.6
        action.operator("bl.make_lods", text="GENERATE LODS", icon='MOD_DECIM')


class BL_PT_morphs(bpy.types.Panel):
    bl_label = "2 . Morphs"
    bl_idname = "BL_PT_morphs"
    bl_parent_id = "BL_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bannerlord"
    bl_order = 3

    @classmethod
    def poll(cls, context):
        return False

    def draw(self, context):
        cfg = context.scene.blcfg
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        status = layout.box()
        targets = preview_morph_targets(context, cfg)
        if targets:
            status.label(text="READY: " + ", ".join(ob.name for ob in targets[:2]), icon='CHECKMARK')
        else:
            status.alert = True
            status.label(text="Needs a base mesh named '*_glove'", icon='ERROR')
        status.label(text="Morphs are generated and previewed on gloves only.", icon='INFO')
        bracers = [ob for ob in bpy.context.scene.objects
                   if object_visible(ob) and is_gloves_mesh(ob) and bracer_info(ob)[0]]
        if bracers:
            status.label(text="Bracers (no finger morphs): " + ", ".join(
                ob.name for ob in bracers[:3]), icon='INFO')

        ui_gap(layout)
        preview = layout.box()
        preview.label(text="PREVIEW", icon='PLAY')
        row = preview.row(align=True)
        row.scale_y = 1.35
        row.operator("bl.preview_play", text="PLAY MORPHS", icon='PLAY')
        row.operator("bl.preview_stop", text="Stop", icon='PAUSE')
        row = preview.row(align=True)
        row.label(text="Morph")
        row.prop(cfg, "morph_preview_index", text="")
        row.operator("bl.preview_prev", text="", icon='TRIA_LEFT')
        row.operator("bl.preview_next", text="", icon='TRIA_RIGHT')
        row.operator("bl.preview_reset", text="", icon='LOOP_BACK')
        preview.operator("bl.check_morphs", text="CHECK MORPHS", icon='CHECKMARK')


        ui_gap(layout)
        create = layout.box()
        create.label(text="CREATE MORPHS", icon='SHAPEKEY_DATA')
        action = create.row(align=True)
        action.scale_y = 1.5
        action.operator("bl.make_morphs", text="MAKE MORPHS", icon='ADD')
        action.operator("bl.delete_morphs", text="Delete", icon='TRASH')

        ui_gap(layout)
        source = layout.box()
        source.label(text="MORPH SOURCE", icon='EYEDROPPER')
        row = source.row(align=True)
        row.prop(cfg, "hand_ref", text="Reference")
        row.operator("bl.pick_hand", text="", icon='EYEDROPPER')
        row.operator("bl.clear_hand", text="Auto", icon='FILE_REFRESH')

        ui_gap(layout)
        options = layout.box()
        options.label(text="OPTIONS", icon='PREFERENCES')
        row = options.row(align=True)
        row.prop(cfg, "morph_count")
        row.prop(cfg, "morph_frame_offset")
        options.prop(cfg, "morph_reweight_body")
        options.prop(cfg, "morph_remove_bind_offset")
        options.prop(cfg, "morph_transfer_weights")
        options.prop(cfg, "morph_replace")


class BL_PT_cloth(bpy.types.Panel):
    bl_label = "3 . Cloth"
    bl_idname = "BL_PT_cloth"
    bl_parent_id = "BL_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bannerlord"
    bl_order = 4
    bl_options = {'DEFAULT_CLOSED'}

    @classmethod
    def poll(cls, context):
        return False

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        prepare = layout.box()
        prepare.label(text="CLOTH VERTEX DATA", icon='COLOR')
        prepare.label(text="Adds a white 'Col' attribute to selected cloth meshes.", icon='INFO')
        prepare.label(text="Exported as vertex colour; cloth physics lives in the game XML.", icon='INFO')
        action = prepare.row()
        action.scale_y = 1.5
        action.operator("bl.add_cloth_alpha", text="ADD CLOTH VERTEX ALPHA", icon='ADD')

        ui_gap(layout)
        tools = layout.box()
        tools.label(text="UTILITY TOOLS", icon='TOOL_SETTINGS')
        tools.operator("bl.strip_morphs", text="Remove Morphs / Vertex Col", icon='TRASH')
        tools.operator("bl.join_morphs", text="Apply Existing Morph Meshes", icon='OUTLINER_OB_MESH')
        tools.operator("bl.batch_shrinkwrap", text="Batch Shrinkwrap (_low -> _high)", icon='MOD_SHRINKWRAP')


class BL_PT_export(bpy.types.Panel):
    bl_label = "5 . Export"
    bl_idname = "BL_PT_export"
    bl_parent_id = "BL_PT_main"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Bannerlord"
    bl_order = 6

    @classmethod
    def poll(cls, context):
        return False

    def draw(self, context):
        cfg = context.scene.blcfg
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False

        options = layout.box()
        options.label(text="EXPORT OPTIONS", icon='PREFERENCES')
        options.prop(cfg, "write_xml")
        options.prop(cfg, "alpha_material_flags")
        options.prop(cfg, "export_incremental")
        if cfg.export_cache_note:
            options.label(text=cfg.export_cache_note, icon='INFO')
        options.operator("bl.clear_export_cache", icon='TRASH')

        ui_gap(layout)
        names = layout.box()
        names.label(text="ITEM NAMES", icon='FONT_DATA')
        names.label(text="Shown in the inventory and game; empty = automatic name.", icon='INFO')
        names.prop(cfg, "item_name_body")
        names.prop(cfg, "item_name_boots")
        names.prop(cfg, "item_name_gloves")
        names.prop(cfg, "item_name_helmet")
        names.prop(cfg, "item_name_shoulder")

        ui_gap(layout)
        progress = layout.box()
        progress.label(text="EXPORT PROGRESS", icon='TIME')
        progress.progress(factor=cfg.export_progress, type='BAR',
                          text=cfg.export_status or "Idle")

        ui_gap(layout)
        send = layout.box()
        send.label(text="DIRECT GAME EXPORT", icon='FILE_REFRESH')
        send.scale_y = 1.5
        send.operator("bl.send_to_kit", text="EXPORT TO BANNERLORD", icon='EXPORT')
        row = send.row(align=True)
        row.operator("bl.open_game", text="Open Game", icon='PLAY')
        row.operator("bl.open_editor", text="Open Editor", icon='PREFERENCES')


_classes = (
    BLConfig,
    BL_OT_auto_prepare,
    BL_OT_autodetect,
    BL_OT_toggle_reference_visibility,
    BL_OT_pick_body,
    BL_OT_toggle_exclude,
    BL_OT_transfer_weights,
    BL_OT_weight_missing,
    BL_OT_split_cloak,
    BL_OT_clear_weights,
    BL_OT_smooth_selected,
    BL_OT_finish_weights,
    BL_OT_fix_bannerlord_weights,
    BL_OT_delete_empty,
    BL_OT_make_lods,
    BL_OT_make_slim,
    BL_OT_apply_textures,
    BL_OT_apply_materials,
    BL_OT_send_to_kit,
    BL_OT_clear_export_cache,
    BL_OT_open_game,
    BL_OT_open_editor,
    BL_OT_validate,
    BL_OT_add_cloth_alpha,
    BL_OT_strip_morphs,
    BL_OT_make_morphs,
    BL_OT_delete_morphs,
    BL_OT_pick_hand,
    BL_OT_clear_hand,
    BL_OT_preview_play,
    BL_OT_preview_stop,
    BL_OT_preview_next,
    BL_OT_preview_prev,
    BL_OT_preview_reset,
    BL_OT_check_morphs,
    BL_OT_join_morphs,
    BL_OT_rename_by_material,
    BL_OT_open_export,
    BL_OT_batch_shrinkwrap,
    BL_OT_use_existing_module,
    BL_OT_create_module,
    BL_OT_prepare_module_assets,
    BL_OT_open_module_folder,
    BL_OT_open_project_sources,
    BL_OT_validate_editor_module,
    BL_PT_main,
    BL_PT_project,
    BL_PT_weights,
    BL_PT_morphs,
    BL_PT_cloth,
    BL_PT_lods,
    BL_PT_export,
    BL_PT_materials,
)


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.blcfg = bpy.props.PointerProperty(type=BLConfig)
    log("Bannerlord Bridge %s on Blender %s (%s)" % (
        ".".join(str(part) for part in bl_info["version"]),
        bpy.app.version_string,
        "Windows" if plat.WINDOWS else ("macOS" if plat.MACOS else "Linux")))


def unregister():
    if hasattr(bpy.types.Scene, 'blcfg'):
        del bpy.types.Scene.blcfg
    for cls in reversed(_classes):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass


if __name__ == "__main__":
    register()
