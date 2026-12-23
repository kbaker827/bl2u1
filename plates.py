"""Per-plate analysis and export for multi-plate Bambu projects.

Ported from upstream josuanbn/bl2u1 PR #9 into the fork's module layout.
converter.py builds the U1 settings; this module works out which filament
slots each plate really uses and rewrites the geometry files:

* read_project() resolves every build instance to its plate and counts the
  slots it needs (object and part extruders, painted triangles in internal and
  external meshes, support filaments and scheduled tool changes). Off-plate
  copies of assigned parts are omitted and reported; any other unassigned
  object is an error.
* check_limit() enforces the U1's four toolheads per plate, not per project.
* combined_replacements() rewrites one project that keeps the original slot
  numbers, with each plate's objects moved onto the matching U1 bed.
* write_plate() writes a compact project for one plate, with its slots
  renumbered 1..n (paint included).
* Bambu's height-based tool changes and variable layer heights are rebuilt
  from validated numbers; source G-code is never copied.

Projects without a Bambu plate layout are not handled here (has_plate_layout
returns False) and convert exactly as before.
"""

import copy
import json
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import pairwise
from xml.parsers import expat

from defusedxml.ElementTree import fromstring as safe_fromstring

from utils import ConversionError

MODELS  = 'Metadata/model_settings.config'
SLICE   = 'Metadata/slice_info.config'
MAIN    = '3D/3dmodel.model'
RELS    = '3D/_rels/3dmodel.model.rels'
HEIGHTS = 'Metadata/layer_heights_profile.txt'
LAYERS  = 'Metadata/custom_gcode_per_layer.xml'
CORE = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
PROD = 'http://schemas.microsoft.com/3dmanufacturing/production/2015/06'
ET.register_namespace('', CORE)
ET.register_namespace('p', PROD)
ET.register_namespace('BambuStudio', 'http://schemas.bambulab.com/package/2021')

MAX_TOOLS      = 4
MAX_PLATES     = 40
MAX_XML_BYTES  = 512 * 1024 ** 2     # 3dmodel.model may hold inline meshes
MAX_LAYER_FILE = 1024 ** 2
MAX_HEIGHTS    = 4 * 1024 ** 2

# Minimal slice info for per-plate files (the same header as the U1 template).
SLICE_HEADER = (b'<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <header>\n'
                b'    <header_item key="X-BBL-Client-Type" value="slicer"/>\n'
                b'    <header_item key="X-BBL-Client-Version" value=""/>\n  </header>\n</config>\n')

PAINT = re.compile(rb'(\b(?:paint_color|(?:[\w.-]+:)?mmu_segmentation)\s*=\s*")([0-9a-fA-F]+)(")')
PAINT_COUNT = re.compile(rb'\b(?:paint_color|(?:[\w.-]+:)?mmu_segmentation)\s*=')
NUM = re.compile(r'[1-9][0-9]{0,4}\Z')
_HEIGHT_RE = re.compile(r'[0-9]{1,3}(?:\.[0-9]{1,20})?')
_COLOR_RE = re.compile(r'#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?')
UNASSIGNED = "Some build objects aren't assigned to a plate. Move them onto a plate in Bambu Studio."


class PlateError(ConversionError):
    """The plate layout can't be converted (message is safe to show)."""


# ---------------------------------------------------------------------------
# Small XML helpers
# ---------------------------------------------------------------------------
def _read(z: zipfile.ZipFile, name: str, limit: int = MAX_XML_BYTES) -> bytes:
    info = z.getinfo(name)
    if info.file_size > limit:
        raise PlateError(f'{name} is too large')
    return z.read(info)


def _xml(z: zipfile.ZipFile, name: str) -> ET.Element:
    try:
        return safe_fromstring(_read(z, name))
    except (ET.ParseError, ValueError) as e:
        raise PlateError(f'Could not read {name}') from e


def tree(el: ET.Element) -> bytes:
    return ET.tostring(el, encoding='utf-8', xml_declaration=True)


def metas(el: ET.Element) -> dict:
    return {m.get('key'): m.get('value') for m in el.findall('metadata')}


def meta_set(el: ET.Element, key: str, value) -> None:
    node = el.find(f'metadata[@key="{key}"]')
    if node is None:
        node = ET.SubElement(el, 'metadata', key=key)
    node.set('value', str(value))


def has_plate_layout(z: zipfile.ZipFile) -> bool:
    """True for Bambu projects with plates; others keep whole-project conversion."""
    names = set(z.namelist())
    if MODELS not in names or MAIN not in names:
        return False
    try:
        return _xml(z, MODELS).find('plate') is not None
    except PlateError:
        return False


# ---------------------------------------------------------------------------
# Painted triangles
# ---------------------------------------------------------------------------
def parse_paint(value: bytes, replace: dict | None = None) -> tuple[set, bytes]:
    """Read Bambu TriangleSelector nibbles right to left.

    The low two bits encode a split into 2-4 children. A leaf stores the slot
    in the high bits, with an extra nibble for slots 3 and up. Slot 0 inherits
    its part's material. All split nodes are preserved when renumbering leaves.
    """
    raw = [int(c, 16) for c in value.decode()[::-1]]
    out: list[int] = []
    used: set[int] = set()
    idx = 0

    def step(depth):
        nonlocal idx
        if depth > 20 or idx == len(raw):
            raise PlateError('Unsupported or damaged painted triangle.')
        n = raw[idx]
        idx += 1
        split = n & 3
        if split:
            out.append(n)
            for _ in range(split + 1):
                step(depth + 1)
            return
        state = n >> 2
        if state == 3:
            if idx == len(raw):
                raise PlateError('Missing painted filament ID.')
            state += raw[idx]
            idx += 1
        if state:
            used.add(state)
        if replace is not None and state:
            if state not in replace:
                raise PlateError('Unmapped painted filament.')
            state = replace[state]
        out.extend([12, state - 3] if state >= 3 else [state << 2])

    step(0)
    if idx != len(raw):
        raise PlateError('Unrecognized painted triangle encoding.')
    return used, ''.join(format(x, 'X') for x in out[::-1]).encode()


def paint_in(data: bytes, remap: dict | None = None) -> tuple[bytes, set]:
    """Return (data with paint renumbered by remap, slots painted)."""
    used: set[int] = set()
    if not PAINT_COUNT.search(data):
        return data, used
    count = sum(1 for _ in PAINT_COUNT.finditer(data))

    def sub(m):
        ids, value = parse_paint(m[2], remap)
        used.update(ids)
        return m[1] + value + m[3] if remap is not None else m[0]

    if remap is None:
        for match in PAINT.finditer(data):
            sub(match)
            count -= 1
    else:
        data, rewritten = PAINT.subn(sub, data)
        count -= rewritten
    if count:
        raise PlateError('Unsupported painted triangle attribute.')
    return data, used


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------
def bed_bounds(config: dict) -> tuple[list[float], list[float]]:
    area = config.get('printable_area')
    if not isinstance(area, list) or any(not isinstance(p, str) for p in area):
        raise PlateError('Missing print bed geometry.')
    try:
        pts = [tuple(map(float, p.split('x'))) for p in area]
    except ValueError:
        raise PlateError('Unsupported print bed geometry.') from None
    if len(pts) < 4 or any(len(p) != 2 or not all(math.isfinite(c) for c in p) for p in pts):
        raise PlateError('Unsupported print bed geometry.')
    lo = [min(p[i] for p in pts) for i in range(2)]
    hi = [max(p[i] for p in pts) for i in range(2)]
    if hi[0] <= lo[0] or hi[1] <= lo[1]:
        raise PlateError('Unsupported print bed geometry.')
    return lo, hi


def transform_values(node: ET.Element) -> list[float]:
    try:
        values = [float(v) for v in node.get('transform', '1 0 0 0 1 0 0 0 1 0 0 0').split()]
    except ValueError:
        raise PlateError('Invalid geometry transform.') from None
    if len(values) != 12 or not all(math.isfinite(v) for v in values):
        raise PlateError('Invalid geometry transform.')
    return values


def translate(item: ET.Element, dx: float, dy: float) -> None:
    fields = item.get('transform', '1 0 0 0 1 0 0 0 1 0 0 0').split()
    nums = transform_values(item)
    fields[9] = format(nums[9] + dx, '.12g')
    fields[10] = format(nums[10] + dy, '.12g')
    item.set('transform', ' '.join(fields))


def external_objects(data: bytes) -> dict[str, tuple[int, int]]:
    """Index object byte ranges without building a tree of millions of triangles.

    The original XML (including namespace prefixes) is kept when splitting.
    Expat reports the start of each closing tag, or the next byte for an empty tag.
    """
    if b'\0' in data or b'<!DOCTYPE' in data:
        raise PlateError('Expected an external mesh in UTF-8 without a DTD.')
    parser = expat.ParserCreate(namespace_separator='}')
    objects: dict[str, tuple[int, int]] = {}
    parents: list[str] = []
    current = None
    start = 0

    def begin(name, attrs):
        nonlocal current, start
        tag = name.rsplit('}', 1)[-1]
        if tag == 'component':
            raise PlateError('Nested external mesh links are not supported.')
        if tag == 'object':
            current = attrs.get('id')
            if parents != ['model', 'resources'] or not current or current in objects:
                raise PlateError('Missing or ambiguous external mesh object ID.')
            start = parser.CurrentByteIndex
        parents.append(tag)

    def end(_name):
        if parents.pop() == 'object':
            stop = parser.CurrentByteIndex
            if data.startswith(b'</', stop):
                close = data.index(b'>', stop)
                if data[stop + 2:close].rstrip().split(b':')[-1] == b'object':
                    stop = close + 1
            objects[current] = (start, stop)

    parser.StartElementHandler = begin
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except expat.ExpatError as error:
        raise PlateError('Invalid external mesh XML.') from error
    finally:
        parser.StartElementHandler = parser.EndElementHandler = None
    return objects


def without_objects(data: bytes, omitted: list[tuple[int, int]]) -> bytes:
    """Remove byte ranges in document order, leaving everything else untouched."""
    if not omitted:
        return data
    chunks, view, cursor = [], memoryview(data), 0
    for start, stop in sorted(omitted):
        chunks.append(view[cursor:start])
        cursor = stop
    chunks.append(view[cursor:])
    return b''.join(chunks)


def geometry_dependencies(ids, res, docpaths):
    """Walk internal components and resolve references to external objects by file."""
    references: dict[str, set] = defaultdict(set)
    dependencies: set[str] = set()
    visiting: set[str] = set()

    def collect(key):
        if key in visiting:
            raise PlateError('Circular geometry reference.')
        if key in dependencies:
            return
        visiting.add(key)
        if key not in res:
            raise PlateError('A plate references missing geometry.')
        dependencies.add(key)
        for comp in res[key].findall('.//{*}component'):
            path = comp.get('{' + PROD + '}path')
            if path:
                path = path.lstrip('/')
                if (path == MAIN or path not in docpaths or not path.startswith('3D/')
                        or not path.endswith('.model') or '..' in path.split('/')):
                    raise PlateError('A plate references an unsupported external mesh.')
                references[path].add(comp.get('objectid'))
            else:
                collect(comp.get('objectid'))
        visiting.remove(key)

    for k in ids:
        collect(k)
    return dependencies, references


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class Plate:
    number: int
    name: str
    slug: str
    node: ET.Element
    pairs: list                 # (object_id, build item)
    objects: set
    dependencies: set
    mesh_omissions: dict        # external mesh path -> byte ranges not on this plate
    used: list                  # sorted source slots
    changes: list               # [(height_mm, slot)]
    support: bool

    def plan(self) -> dict:
        return {'number': self.number, 'name': self.name, 'used': self.used,
                'changes': self.changes, 'over_limit': len(self.used) > MAX_TOOLS}


@dataclass
class Project:
    models: ET.Element
    main: ET.Element
    config: dict
    count: int                  # includes empty plates, for the original bed grid
    plates: list
    filament_count: int
    skipped_duplicates: list = field(default_factory=list)
    height_profiles: dict = field(default_factory=dict)

    def plan(self) -> list[dict]:
        return [p.plan() for p in self.plates]

    def blocked(self) -> list[Plate]:
        return [p for p in self.plates if len(p.used) > MAX_TOOLS]


# ---------------------------------------------------------------------------
# Off-plate duplicates
# ---------------------------------------------------------------------------
def duplicate_signature(item, obj, res):
    """Compare self-contained copies, ignoring only IDs, production UUIDs and XY placement."""
    key = item.get('objectid')
    resource = res.get(key)
    if key not in obj or resource is None or item.get('printable', '1') != '1':
        return None
    component = resource.find('{*}components/{*}component')
    if (component is None or not component.get(f'{{{PROD}}}path')
            or len(resource) != 1 or len(resource[0]) != 1):
        return None
    resource, model, placement = map(copy.deepcopy, (resource, obj[key], item))
    resource.attrib.pop('id')
    model.attrib.pop('id')
    placement.attrib.pop('objectid')
    transform = transform_values(placement)
    transform[9:11] = [0, 0]
    placement.set('transform', ' '.join(map(str, transform)))
    for node in (resource, resource[0][0], placement):
        node.attrib.pop(f'{{{PROD}}}UUID', None)
    return tuple(tree(node).strip() for node in (resource, model, placement))


def mesh_footprint(z, component, item):
    """Bound the referenced mesh in build coordinates, relative to the item's XY."""
    part = transform_values(component)
    placement = transform_values(item)
    placement[9:11] = [0, 0]
    low, high = [math.inf] * 2, [-math.inf] * 2
    selected = False

    def transform(point, matrix):
        return [matrix[9 + i] + sum(point[j] * matrix[3 * j + i] for j in range(3)) for i in range(3)]

    def start(name, attrs):
        nonlocal selected
        tag = name.rsplit('}', 1)[-1]
        if tag == 'model' and attrs.get('unit', 'millimeter') != 'millimeter':
            raise PlateError('Only millimeter projects are supported.')
        if tag == 'object':
            selected = attrs.get('id') == component.get('objectid')
        elif selected and tag == 'vertex':
            try:
                point = [float(attrs.get(k, 'nan')) for k in 'xyz']
            except ValueError:
                raise PlateError('Invalid external mesh vertex.') from None
            world = transform(transform(point, part), placement)
            for i in range(2):
                if not math.isfinite(world[i]):
                    raise PlateError('Invalid external mesh vertex.')
                low[i] = min(low[i], world[i])
                high[i] = max(high[i], world[i])

    def end(name):
        nonlocal selected
        if name.rsplit('}', 1)[-1] == 'object':
            selected = False

    # The build item's origin alone cannot prove that the whole object is off the bed.
    parser = expat.ParserCreate(namespace_separator='}')
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        with z.open(component.get(f'{{{PROD}}}path').lstrip('/')) as stream:
            parser.ParseFile(stream)
    except (KeyError, expat.ExpatError) as e:
        raise PlateError('Invalid external mesh XML.') from e
    if not math.isfinite(low[0]):
        raise PlateError('Missing external mesh vertices.')
    return low, high


def _source_beds(project):
    lo, hi = bed_bounds(project.config)
    width, height = hi[0] - lo[0], hi[1] - lo[1]
    cols = math.isqrt(project.count - 1) + 1
    beds = [(lo[0] + i % cols * width * 1.2, lo[1] - i // cols * height * 1.2)
            for i in range(project.count)]
    return beds, width, height


def omit_off_plate_duplicates(z, project, obj, res, instances, assigned):
    """Omit only independent copies whose entire footprint is off every source plate.

    The copy must match an assigned part's geometry, settings and orientation
    exactly; anything else that isn't on a plate blocks the conversion.
    """
    missing = [key for key, items in instances.items()
               for i in range(len(items)) if (key, i) not in assigned]
    if not missing:
        return
    linked = {c.get('objectid') for c in project.main.findall('.//{*}component')
              if not c.get(f'{{{PROD}}}path')}
    if any(key in linked or len(instances[key]) != 1 or not NUM.fullmatch(key or '')
           for key in missing):
        raise PlateError(UNASSIGNED)

    beds, width, height = _source_beds(project)
    originals = defaultdict(list)
    for plate in project.plates:
        for key, item in plate.pairs:
            if key in project.height_profiles:
                continue                     # a curve on either copy changes the print
            signature = duplicate_signature(item, obj, res)
            if signature:
                originals[signature].append((item, beds[plate.number - 1]))

    footprints = {}
    for key in missing:
        item = instances[key][0]
        signature = duplicate_signature(item, obj, res)
        if key in project.height_profiles or signature not in originals:
            raise PlateError(UNASSIGNED)
        if signature not in footprints:
            low, high = mesh_footprint(z, res[key][0][0], item)
            for source, (x, y) in originals[signature]:
                sx, sy = transform_values(source)[9:11]
                if (x <= sx + low[0] <= sx + high[0] <= x + width
                        and y <= sy + low[1] <= sy + high[1] <= y + height):
                    break
            else:
                raise PlateError(UNASSIGNED)
            footprints[signature] = low, high
        low, high = footprints[signature]
        dx, dy = transform_values(item)[9:11]
        if any(dx + low[0] <= x + width and dx + high[0] >= x
               and dy + low[1] <= y + height and dy + high[1] >= y for x, y in beds):
            raise PlateError(UNASSIGNED)

    # Only the parsed copies change, and only after every omission is proven safe.
    for key in missing:
        project.main.find('{*}build').remove(instances[key][0])
        project.main.find('{*}resources').remove(res[key])
        project.models.remove(obj[key])
    for group in project.models.findall('assemble'):
        for entry in group.findall('assemble_item'):
            if entry.get('object_id') in missing:
                group.remove(entry)
    project.skipped_duplicates.extend(missing)


# ---------------------------------------------------------------------------
# Tool changes and variable layer heights
# ---------------------------------------------------------------------------
def _height(value) -> float:
    """A positive decimal distance in mm, never a slicer expression."""
    if not _HEIGHT_RE.fullmatch(str(value)) or float(value) <= 0:
        raise PlateError('Invalid tool change or layer height.')
    return float(value)


def read_tool_changes(z) -> dict[int, list[tuple[float, int]]]:
    """Read only Bambu's declarative height/slot pairs, never arbitrary G-code."""
    if LAYERS not in z.namelist():
        return {}
    data = _read(z, LAYERS, MAX_LAYER_FILE)
    error = 'Only height-based tool changes are supported. Remove other custom layer commands.'
    if b'\0' in data or b'<!DOCTYPE' in data:
        raise PlateError(error)
    try:
        root = safe_fromstring(data)
    except (ET.ParseError, ValueError):
        raise PlateError(error) from None
    if (root.tag != 'custom_gcodes_per_layer' or root.attrib
            or any((n.text or '').strip() or (n.tail or '').strip() for n in root.iter())):
        raise PlateError(error)
    changes, seen = {}, set()
    for plate in root:
        if (plate.tag != 'plate' or plate.attrib or len(plate) < 2
                or plate[0].tag != 'plate_info' or set(plate[0].attrib) != {'id'}
                or not NUM.fullmatch(plate[0].get('id'))
                or plate[-1].tag != 'mode' or plate[-1].attrib != {'value': 'MultiAsSingle'}
                or any(len(child) for child in plate)):
            raise PlateError(error)
        number = int(plate[0].get('id'))
        if number in seen:
            raise PlateError('Repeated plate in layer commands.')
        seen.add(number)
        events = []
        for layer in plate[1:-1]:
            if (layer.tag != 'layer'
                    or set(layer.attrib) != {'type', 'extruder', 'top_z', 'gcode', 'color', 'extra'}
                    or layer.get('type') != '2' or layer.get('gcode') != 'tool_change'
                    or layer.get('extra') != '' or not NUM.fullmatch(layer.get('extruder'))
                    or not _COLOR_RE.fullmatch(layer.get('color'))):
                raise PlateError(error)
            height = _height(layer.get('top_z'))
            if events and height <= events[-1][0]:
                raise PlateError('Tool changes must have increasing heights.')
            events.append((height, int(layer.get('extruder'))))
        if events:                       # Bambu keeps empty entries for deleted plates
            changes[number] = events
    return changes


def read_height_profiles(z, instances) -> dict[str, list[str]]:
    """Legacy indices count distinct objects in build order, before any omissions."""
    if HEIGHTS not in z.namelist():
        return {}
    error = 'Unsupported variable layer height profile.'
    try:
        lines = _read(z, HEIGHTS, MAX_HEIGHTS).decode('ascii').splitlines()
    except UnicodeDecodeError:
        raise PlateError(error) from None
    if lines and lines[0] == 'layer_heights_profile_format_version=1':
        lines.pop(0)
    by_id = bool(lines) and lines[0] == 'layer_heights_profile_format_version=2'
    order = list(instances)
    profiles: dict[str, list[str]] = {}
    for raw in lines[1:] if by_id else lines:
        if not raw.strip():
            continue
        key, sep, values = raw.partition('|')
        ref = key.removeprefix('object_id=')
        if not sep or key == ref or not NUM.fullmatch(ref):
            raise PlateError(error)
        if not by_id:
            if int(ref) > len(order):
                raise PlateError(error)
            ref = order[int(ref) - 1]
        if ref not in instances or ref in profiles or not NUM.fullmatch(ref):
            raise PlateError(error)
        fields = values.rstrip(';').split(';')
        if len(fields) < 4 or len(fields) % 2 or any(not _HEIGHT_RE.fullmatch(v) for v in fields):
            raise PlateError(error)
        levels = list(map(float, fields[::2]))
        if levels[0] != 0 or any(b < a for a, b in pairwise(levels)):
            raise PlateError(error)
        profiles[ref] = fields
    return profiles


def _layer_limits(config: dict) -> tuple[float, float]:
    try:
        return (max(map(float, config['min_layer_height'])),
                min(map(float, config['max_layer_height'])))
    except (KeyError, TypeError, ValueError):
        raise PlateError('The U1 template has no layer height limits.') from None


def apply_layer_settings(project: Project, plates: list[Plate], config: dict,
                         files: dict[str, bytes]) -> None:
    """Keep the source layer grid for tool changes and write height curves by object ID."""
    if any(p.changes for p in project.plates) or project.height_profiles:
        minimum, maximum = _layer_limits(config)
        for key in ('initial_layer_print_height', 'layer_height'):
            value = _height(project.config.get(key))
            if not minimum <= value <= maximum:
                raise PlateError("Source layer heights are outside the U1 profile's range.")
            config[key] = str(value)
    if not project.height_profiles:
        return
    active = set().union(*(p.objects for p in plates))
    minimum, maximum = _layer_limits(config)
    lines = ['layer_heights_profile_format_version=2']
    for key, fields in project.height_profiles.items():
        if key not in active:
            continue
        if float(fields[-2]) > float(config.get('printable_height', 'inf')) or any(
                not minimum <= float(h) <= maximum for h in fields[1::2]):
            raise PlateError("Variable layer heights are outside the U1 profile's range.")
        if any(p.changes and key in p.objects for p in plates):
            raise PlateError('Variable heights and scheduled tool changes on the same plate '
                             'are unsupported.')
        lines.append(f'object_id={key}|' + ';'.join(fields))
    if len(lines) > 1:
        files[HEIGHTS] = ('\n'.join(lines) + '\n').encode('ascii')


def tool_change_file(plates: list[Plate], config: dict,
                     remap: dict | None = None) -> dict[str, bytes]:
    """Rebuild tool changes from validated numbers and the edited palette.

    remap renumbers slots (and the plate, to 1) for a per-plate file.
    """
    if not any(p.changes for p in plates):
        return {}
    first, step = float(config['initial_layer_print_height']), float(config['layer_height'])
    top = float(config.get('printable_height', 'inf'))
    root = ET.Element('custom_gcodes_per_layer')
    for p in plates:
        if not p.changes:
            continue
        node = ET.SubElement(root, 'plate')
        ET.SubElement(node, 'plate_info', id=str(1 if remap is not None else p.number))
        last_layer = -1
        for height, old in p.changes:
            index = round((height - first) / step)
            # Source heights are serialized from single-precision slicer coordinates.
            if height > top or index <= last_layer or abs(first + index * step - height) > 0.0001:
                raise PlateError('Tool change heights must fall on distinct printable layers.')
            last_layer = index
            slot = remap[old] if remap is not None else old
            ET.SubElement(node, 'layer', top_z=str(height), type='2', extruder=str(slot),
                          color=config['filament_colour'][slot - 1][:7], extra='',
                          gcode='tool_change')
        ET.SubElement(node, 'mode', value='MultiAsSingle')
    return {LAYERS: tree(root)}


# ---------------------------------------------------------------------------
# Reading the project
# ---------------------------------------------------------------------------
def _slot(value, what: str) -> int:
    if not NUM.fullmatch(str(value)):
        raise PlateError(f'Invalid {what} filament ID.')
    return int(value)


def read_project(z: zipfile.ZipFile, cfg: dict, filament_count: int) -> Project:
    """Resolve build instances and compute the slots each plate uses."""
    zroot = _xml(z, MODELS)
    main = _xml(z, MAIN)
    ps = zroot.findall('plate')
    obj = {o.get('id'): o for o in zroot.findall('object')}
    resources = main.find('{*}resources')
    build = main.find('{*}build')
    if resources is None or build is None or not 1 <= len(ps) <= MAX_PLATES:
        raise PlateError('Missing or unsupported Bambu plate layout.')
    if main.get('unit', 'millimeter') != 'millimeter':
        raise PlateError('Only millimeter projects are supported.')
    res = {o.get('id'): o for o in resources.findall('{*}object')}
    if (None in obj or None in res or len(obj) != len(zroot.findall('object'))
            or len(res) != len(resources.findall('{*}object'))):
        raise PlateError('Missing or ambiguous object IDs.')
    instances = defaultdict(list)
    for i in build.findall('{*}item'):
        instances[i.get('objectid')].append(i)
    docpaths = set(z.namelist())
    changes = read_tool_changes(z)
    external: dict[str, tuple] = {}
    result: list[Plate] = []
    assigned: set = set()
    support_on = cfg.get('enable_support') in ('1', True)
    for idx, p in enumerate(ps, 1):
        label = metas(p)
        if label.get('plater_id') != str(idx):
            raise PlateError('The Bambu plate numbers are missing or out of order.')
        pairs = []
        for m in p.findall('model_instance'):
            d = metas(m)
            key = d.get('object_id')
            try:
                ii = int(d.get('instance_id', ''))
            except ValueError:
                raise PlateError('Ambiguous build instance membership.') from None
            if key not in obj or not 0 <= ii < len(instances[key]) or (key, ii) in assigned:
                raise PlateError('Ambiguous build instance membership.')
            assigned.add((key, ii))
            pairs.append((key, instances[key][ii]))
        if not pairs:
            continue
        ids = {key for key, _ in pairs}
        dependencies, references = geometry_dependencies(ids, res, docpaths)
        events = changes.pop(idx, [])
        used = {slot for _, slot in events}
        for k in ids:
            o = obj[k]
            if events and any(m.get('key') in ('layer_height', 'initial_layer_print_height')
                              for m in o.iter('metadata')):
                raise PlateError('Tool changes with object-specific layer heights are unsupported.')
            value = metas(o).get('extruder', '1')
            used.add(_slot('1' if value == '0' else value, 'object'))
            for part in o.findall('part'):
                value = metas(part).get('extruder', '0')
                if value != '0':
                    used.add(_slot(value, 'part'))
        support = support_on or any(
            m.get('key') == 'enable_support' and m.get('value') == '1'
            for k in ids for m in obj[k].iter('metadata'))
        if support:
            for key in ('support_filament', 'support_interface_filament'):
                values = [cfg.get(key, '0')] + [
                    m.get('value') for k in ids for m in obj[k].iter('metadata')
                    if m.get('key') == key]
                for val in values:
                    if str(val) != '0':
                        used.add(_slot(val, 'support'))
        for k in dependencies:
            used.update(paint_in(tree(res[k]))[1])
        mesh_omissions = {}
        for path, selected in references.items():
            if path not in external:
                data = _read(z, path)
                spans = external_objects(data)
                external[path] = (spans, {key: paint_in(data[a:b])[1]
                                          for key, (a, b) in spans.items()})
            spans, painted = external[path]
            if not selected <= spans.keys():
                raise PlateError('A component references a missing external mesh object.')
            for key in selected:
                used.update(painted[key])
            mesh_omissions[path] = [span for key, span in spans.items() if key not in selected]
        name = label.get('plater_name') or f'Plate {idx}'
        slug = re.sub(r'[^0-9A-Za-z]+', '-', label.get('plater_name') or '').strip('-')[:45]
        result.append(Plate(idx, name, slug or 'U1', p, pairs, ids, dependencies,
                            mesh_omissions, sorted(used), events, support))
    if changes:
        raise PlateError('A tool change refers to a missing or empty plate.')
    if not result:
        raise PlateError(UNASSIGNED)
    if any(x > filament_count for p in result for x in p.used):
        raise PlateError('A plate uses a filament that is missing from the project.')
    project = Project(zroot, main, cfg, len(ps), result, filament_count)
    project.height_profiles = read_height_profiles(z, instances)
    omit_off_plate_duplicates(z, project, obj, res, instances, assigned)
    return project


def check_limit(project: Project) -> None:
    """The U1 has four toolheads: each plate, not the whole project, must fit."""
    blocked = project.blocked()
    if blocked:
        raise PlateError(
            'More than four filaments on '
            + ', '.join(f'plate {p.number} ({p.name})' for p in blocked)
            + '. Reduce those plates to four filaments in your slicer and upload again.'
            ' No colours were dropped.')


def check_separable(z: zipfile.ZipFile) -> None:
    """Layer-range overrides refer to the original object IDs and can't be split."""
    for path in z.namelist():
        name = path.lower()
        if path != LAYERS and name.startswith('metadata/') and (
                'custom_gcode' in name or 'layer_config_ranges' in name):
            raise PlateError('Remove custom layer commands and layer-range overrides before '
                             'exporting separate plates.')


# ---------------------------------------------------------------------------
# Export helpers shared by both modes
# ---------------------------------------------------------------------------
def flush_settings(config: dict, source: dict, order: list[int]) -> None:
    """Size the flush matrix to the output slots, reusing the source's volumes."""
    size = len(config['filament_colour'])
    n = len(order)
    matrix = source.get('flush_volumes_matrix')
    src_n = math.isqrt(len(matrix)) if isinstance(matrix, list) else 0
    valid = (src_n > 0 and src_n ** 2 == len(matrix) and all(o <= src_n for o in order)
             and all(re.fullmatch(r'\d+(?:\.\d+)?', str(x)) for x in matrix))
    config['flush_volumes_matrix'] = [
        str(matrix[(order[i] - 1) * src_n + order[j] - 1]) if valid and i < n and j < n
        else '0' if i == j else '140'
        for i in range(size) for j in range(size)
    ]
    config['flush_volumes_vector'] = ['140'] * (2 * size)


def support_settings(config: dict, source: dict, plates: list[Plate],
                     remap: dict | None = None) -> None:
    for key in ('support_filament', 'support_interface_filament'):
        value = str(source.get(key, '0')) if any(p.support for p in plates) else '0'
        if value != '0' and NUM.fullmatch(value):
            value = str(remap.get(int(value), 0)) if remap is not None else value
        config[key] = value if NUM.fullmatch(value) else '0'


def _clean_plate_node(plate: ET.Element, size: int, extra=()) -> None:
    for el in plate.findall('metadata'):
        key = el.get('key', '')
        if key.startswith('filament_') or key in ('gcode_file', 'gcode_md5', 'bed_type', *extra):
            plate.remove(el)
    meta_set(plate, 'filament_map_mode', 'Auto For Flush')
    meta_set(plate, 'filament_maps', ' '.join(['1'] * size))


def _keep_resource(name: str) -> bool:
    return name in ('[Content_Types].xml', '_rels/.rels') or (
        name.startswith('Auxiliaries/') and '..' not in name.split('/')
        and name.lower().endswith(('.png', '.jpg', '.jpeg', '.webp')))


def is_generated_gcode(name: str) -> bool:
    """Bambu G-code from a sliced project must never reach a U1 download."""
    return name.lower().endswith(('.gcode', '.gcode.md5'))


# ---------------------------------------------------------------------------
# Combined export: one project, original slots
# ---------------------------------------------------------------------------
def combined_replacements(z: zipfile.ZipFile, project: Project,
                          config: dict) -> dict[str, bytes]:
    """Rewrite geometry and layer files for one project that keeps every slot.

    Works on copies, so exporting the same parsed project twice can't move the
    objects twice. config (the U1 settings) is updated in place.
    """
    resources = project.main.find('{*}resources')
    project = copy.deepcopy(project, {id(resources): resources})
    plates, models = project.plates, project.models
    size = len(config['filament_colour'])
    order = list(range(1, project.filament_count + 1))
    flush_settings(config, project.config, order)
    support_settings(config, project.config, plates)

    try:
        slo, shi = bed_bounds(project.config)
        dlo, dhi = bed_bounds(config)
    except PlateError:
        slo = None                       # unknown bed: keep the source positions
    if slo is not None:
        dw, dh = [(dhi[i] - dlo[i]) - (shi[i] - slo[i]) for i in range(2)]
        dx, dy = [(dlo[i] + dhi[i] - slo[i] - shi[i]) / 2 for i in range(2)]
        cols = math.isqrt(project.count - 1) + 1
        for p in plates:
            i = p.number - 1
            for _, el in p.pairs:
                translate(el, dx + (i % cols) * dw * 1.2, dy - (i // cols) * dh * 1.2)

    for plate in models.findall('plate'):
        _clean_plate_node(plate, size)
    supported = set().union(*(p.objects for p in plates if p.support))
    for obj in models.findall('object'):
        if metas(obj).get('extruder', '0') == '0':
            meta_set(obj, 'extruder', 1)
        if obj.get('id') not in supported:
            for m in obj.iter('metadata'):
                if m.get('key') in ('support_filament', 'support_interface_filament'):
                    m.set('value', '0')
    for node in models.findall('assemble'):
        models.remove(node)

    files: dict[str, bytes] = {}
    apply_layer_settings(project, plates, config, files)
    files.update(tool_change_file(plates, config))
    files[MAIN] = tree(project.main)
    files[MODELS] = tree(models)
    return files


# ---------------------------------------------------------------------------
# Separate export: one compact project per plate
# ---------------------------------------------------------------------------
def write_plate(z: zipfile.ZipFile, project: Project, p: Plate, config: dict,
                dest) -> dict[int, int]:
    """Write plate p as its own U1 project; return {source slot: new slot}.

    config holds the U1 settings for the plate's slots (in p.used order) and
    is updated in place.
    """
    remap = {v: i + 1 for i, v in enumerate(p.used)}
    size = len(config['filament_colour'])
    members = set(z.namelist())
    flush_settings(config, project.config, p.used)
    support_settings(config, project.config, [p], remap)

    src_lo, src_hi = bed_bounds(project.config)
    dst_lo, dst_hi = bed_bounds(config)
    width, height = src_hi[0] - src_lo[0], src_hi[1] - src_lo[1]
    cols = math.isqrt(project.count - 1) + 1
    idx = p.number - 1
    dx = (dst_lo[0] + dst_hi[0] - src_lo[0] - src_hi[0]) / 2 - (idx % cols) * width * 1.2
    dy = (dst_lo[1] + dst_hi[1] - src_lo[1] - src_hi[1]) / 2 + (idx // cols) * height * 1.2

    main = copy.deepcopy(project.main)
    res = main.find('{*}resources')
    for o in list(res):
        if o.tag.endswith('}object') and o.get('id') not in p.dependencies:
            res.remove(o)
    build = main.find('{*}build')
    for child in list(build):
        build.remove(child)
    for _, item in p.pairs:
        new = copy.deepcopy(item)
        translate(new, dx, dy)
        build.append(new)

    models = ET.Element(project.models.tag, project.models.attrib)
    for o in project.models.findall('object'):
        if o.get('id') not in p.objects:
            continue
        c = copy.deepcopy(o)
        if metas(c).get('extruder', '0') == '0':
            meta_set(c, 'extruder', 1)
        for m in c.iter('metadata'):
            key, v = m.get('key'), m.get('value')
            if key not in ('extruder', 'support_filament', 'support_interface_filament') or v == '0':
                continue
            if not p.support and key != 'extruder':
                m.set('value', '0')
                continue
            m.set('value', str(remap[int(v)]))
        models.append(c)
    plate = copy.deepcopy(p.node)
    thumbs = ('thumbnail_file', 'thumbnail_no_light_file', 'top_file', 'pick_file')
    _clean_plate_node(plate, size, thumbs)
    meta_set(plate, 'plater_id', 1)
    # A split file has zero-based instance indices local to the kept objects.
    counts: dict[str, int] = defaultdict(int)
    for m in plate.findall('model_instance'):
        k = metas(m)['object_id']
        meta_set(m, 'instance_id', counts[k])
        counts[k] += 1
    models.append(plate)

    files: dict[str, bytes] = {}
    apply_layer_settings(project, [p], config, files)
    files.update(tool_change_file([p], config, remap))
    files[MAIN] = paint_in(tree(main), remap)[0]
    files[SLICE] = SLICE_HEADER
    for key, stem in zip(thumbs, ('plate', 'plate_no_light', 'top', 'pick')):
        original = metas(p.node).get(key, '')
        if (original in members and original.startswith('Metadata/')
                and original.endswith('.png') and '..' not in original.split('/')):
            target = f'Metadata/{stem}_1.png'
            files[target] = _read(z, original)
            meta_set(plate, key, target)
    files[MODELS] = tree(models)
    if RELS in members:
        rels = _xml(z, RELS)
        for node in list(rels):
            target = node.get('Target', '')
            path = (target.lstrip('/') if target.startswith('/')
                    else posixpath.normpath(posixpath.join('3D', target)))
            if path not in p.mesh_omissions:
                rels.remove(node)
        namespace = rels.tag.split('}')[0].lstrip('{')
        for child in rels.iter():
            child.tag = child.tag.rsplit('}', 1)[-1]
        rels.set('xmlns', namespace)
        files[RELS] = tree(rels)
    files['Metadata/project_settings.config'] = json.dumps(
        config, indent=4, ensure_ascii=False).encode('utf-8')

    with zipfile.ZipFile(dest, 'w', compression=zipfile.ZIP_DEFLATED) as out:
        for name, data in files.items():
            out.writestr(name, data)
        for name, omitted in sorted(p.mesh_omissions.items()):
            out.writestr(name, paint_in(without_objects(_read(z, name), omitted), remap)[0])
        for name in sorted(members):
            if _keep_resource(name) and name not in files:
                out.writestr(name, _read(z, name))
    return remap


def plate_filename(p: Plate) -> str:
    return f'Plate-{p.number:02}-{p.slug}.3mf'


def filament_map(entries: list[tuple[str, dict[int, int]]], choices: list[dict]) -> str:
    lines = ['Snapmaker U1 projects by plate',
             'Open each .3mf in Snapmaker Orca and slice it there. Do not reuse Bambu G-code.',
             'Numbers below are project slots, not which spool is already loaded in the printer.',
             '']
    for filename, remap in entries:
        lines.append(filename)
        lines.append(', '.join(
            f"Bambu {k} -> U1 {v} ({choices[k - 1]['color'].upper()} {choices[k - 1]['type']})"
            for k, v in remap.items()))
        lines.append('')
    return '\n'.join(lines)
