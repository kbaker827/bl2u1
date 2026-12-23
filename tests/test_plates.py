"""Per-plate filament limit and per-plate export (ported from upstream PR #9)."""

import io
import json
import math
import xml.etree.ElementTree as ET
import zipfile

import pytest

import converter
import plates
from conftest import read_settings

SOURCE_BED = ['0x0', '180x0', '180x180', '0x180']
SHARED = '3D/Objects/shared.model'
PALETTE = ['#111111', '#222222', '#333333', '#444444', '#555555', '#666666']


def bambu(plate_slots, *, colors=None, settings_extra=None, extra_entries=None,
          main_objects=None, plate_names=None, extra_items='', extra_models=''):
    """Build a Bambu-style multi-plate project.

    plate_slots lists each plate's object extruders, e.g. [[1, 2, 3], [4, 5, 6]];
    object ids are numbered 1, 2, ... across plates. Plate n (0-based) sits in
    Bambu's grid at x = 90 + 216 * (n % cols), y = 90 - 216 * (n // cols).
    """
    colors = colors or PALETTE[:max(max(p) for p in plate_slots if p)]
    cfg = {
        'filament_colour': list(colors),
        'filament_type': ['PLA'] * len(colors),
        'printable_area': SOURCE_BED,
        'layer_height': '0.16',
        'initial_layer_print_height': '0.2',
        'enable_support': '0',
        'different_settings_to_system': ['', '', ''],
        **(settings_extra or {}),
    }
    cols = math.isqrt(len(plate_slots) - 1) + 1
    objects, resources, items, plate_xml = [], [], [], []
    oid = 0
    for n, slots in enumerate(plate_slots):
        instances = []
        x, y = 90 + 216 * (n % cols), 90 - 216 * (n // cols)
        for slot in slots:
            oid += 1
            objects.append(f'<object id="{oid}"><metadata key="extruder" value="{slot}"/></object>')
            resources.append((main_objects or {}).get(oid, f'<object id="{oid}"/>'))
            items.append(f'<item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 {x} {y} 0"/>')
            instances.append(
                f'<model_instance><metadata key="object_id" value="{oid}"/>'
                f'<metadata key="instance_id" value="0"/></model_instance>')
        name = (plate_names or {}).get(n + 1)
        label = f'<metadata key="plater_name" value="{name}"/>' if name else ''
        plate_xml.append(f'<plate><metadata key="plater_id" value="{n + 1}"/>{label}'
                         f'<metadata key="gcode_file" value="Metadata/plate_{n + 1}.gcode"/>'
                         f'{"".join(instances)}</plate>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr(converter.PROJECT_SETTINGS, json.dumps(cfg))
        z.writestr(plates.MODELS, '<config>' + ''.join(objects) + extra_models
                   + ''.join(plate_xml) + '</config>')
        z.writestr(plates.MAIN,
                   f'<model xmlns="{plates.CORE}" xmlns:p="{plates.PROD}"><resources>'
                   + ''.join(resources) + '</resources><build>' + ''.join(items)
                   + extra_items + '</build></model>')
        z.writestr('Metadata/plate_1.gcode', 'G28 ; Bambu G-code, never copied')
        z.writestr('[Content_Types].xml', '<Types/>')
        for name, data in (extra_entries or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


@pytest.fixture
def write(tmp_path):
    def _write(data, name='in.3mf'):
        path = tmp_path / name
        path.write_bytes(data)
        return str(path)
    return _write


@pytest.fixture
def run(profiles, templates, materials, tmp_path):
    def _run(src, mode='combined', colors=None, out='out.bin'):
        dest = str(tmp_path / out)
        result = converter.convert(src, dest, colors or {}, profiles=profiles,
                                   templates=templates, materials=materials, mode=mode)
        return dest, result
    return _run


def build_items(z):
    root = ET.fromstring(z.read(plates.MAIN))
    return [(i.get('objectid'), i.get('transform').split()[9:11])
            for i in root.find(f'{{{plates.CORE}}}build')]


def inner(bundle, name):
    return zipfile.ZipFile(io.BytesIO(bundle.read(name)))


# ---------------------------------------------------------------------------
# Per-plate limit
# ---------------------------------------------------------------------------
def test_analyze_counts_slots_per_plate(write, profiles):
    info = converter.analyze(write(bambu([[1, 2, 3], [4, 5, 6]])), profiles)

    assert len(info['filaments']) == 6
    assert [p['used'] for p in info['plates']] == [[1, 2, 3], [4, 5, 6]]
    assert not any(p['over_limit'] for p in info['plates'])
    assert info['plate_check'] is None


def test_more_than_four_filaments_in_project_is_fine_when_each_plate_fits(write, run):
    out, result = run(write(bambu([[1, 2, 3, 4], [3, 4, 5, 6]])))

    assert result['format'] == '3mf'
    assert len(read_settings(open(out, 'rb').read())['filament_colour']) == 6


@pytest.mark.parametrize('mode', converter.MODES)
def test_five_filaments_on_one_plate_is_rejected_naming_the_plate(write, run, mode):
    src = write(bambu([[1, 2], [1, 2, 3, 4, 5]], plate_names={2: 'Hull'}))

    with pytest.raises(converter.ConversionError, match=r'plate 2 \(Hull\)'):
        run(src, mode)


def test_analyze_flags_the_plate_over_the_limit(write, profiles):
    info = converter.analyze(write(bambu([[1, 2], [1, 2, 3, 4, 5]])), profiles)

    assert [p['over_limit'] for p in info['plates']] == [False, True]


def test_paint_support_and_part_slots_count_toward_the_plate(write, profiles):
    data = bambu([[1]], colors=PALETTE[:5], settings_extra={
        'enable_support': '1', 'support_filament': '3'})
    # Object 1: part on slot 2, paint on slot 4 (nibble 1C = state 3 + 1)
    data = _replace(data, plates.MODELS, lambda s: s.replace(
        '<metadata key="extruder" value="1"/></object>',
        '<metadata key="extruder" value="1"/><part id="1"><metadata key="extruder" '
        'value="2"/></part></object>', 1))
    data = _replace(data, plates.MAIN, lambda s: s.replace(
        '<object id="1"/>',
        '<object id="1"><mesh><triangles><triangle v1="0" v2="1" v3="2" paint_color="1C"/>'
        '</triangles></mesh></object>'))

    info = converter.analyze(write(data), profiles)

    assert info['plates'][0]['used'] == [1, 2, 3, 4]


def test_scheduled_tool_change_counts_toward_the_limit(write, run):
    src = write(bambu([[1, 2, 3, 4], [5]], extra_entries={plates.LAYERS: _schedule(1, 5)}))

    with pytest.raises(converter.ConversionError, match='plate 1'):
        run(src)


def test_files_without_a_plate_layout_convert_as_before(write_3mf, run, profiles):
    src = write_3mf(colors=PALETTE, slice_info=None)

    out, result = run(src)

    assert result == {'format': '3mf', 'plates': None, 'skipped_duplicates': [],
                      'plate_check': None}
    assert len(read_settings(open(out, 'rb').read())['filament_colour']) == 6
    assert converter.analyze(src, profiles)['plates'] is None


def test_unreadable_layout_falls_back_in_combined_but_blocks_separate(write, run, profiles):
    data = _replace(bambu([[1], [2]]), plates.MODELS,
                    lambda s: s.replace('plater_id" value="2"', 'plater_id" value="7"'))
    src = write(data)

    info = converter.analyze(src, profiles)
    assert info['plates'] is None and 'out of order' in info['plate_check']
    _, result = run(src)
    assert result['format'] == '3mf' and 'out of order' in result['plate_check']
    with pytest.raises(converter.ConversionError, match='Cannot export separate plates'):
        run(src, 'separate')


# ---------------------------------------------------------------------------
# Combined export
# ---------------------------------------------------------------------------
def test_combined_keeps_slots_and_moves_each_plate_onto_its_u1_bed(write, run):
    out, _ = run(write(bambu([[1, 2, 3], [4, 5, 6]])))

    with zipfile.ZipFile(out) as z:
        # Source bed 180 mm centred at 90; U1 bed 270 mm centred at 135.5 / 136.
        # Plate 2 sits one U1 bed pitch (270 * 1.2 = 324 mm) to the right.
        assert build_items(z) == [(str(i), ['135.5', '136']) for i in (1, 2, 3)] + \
                                 [(str(i), ['459.5', '136']) for i in (4, 5, 6)]
        models = ET.fromstring(z.read(plates.MODELS))
        assert [plates.metas(p)['filament_maps'] for p in models.findall('plate')] == \
               ['1 1 1 1 1 1'] * 2
        assert all('gcode_file' not in plates.metas(p) for p in models.findall('plate'))
        assert not any(n.endswith('.gcode') for n in z.namelist())
        settings = json.loads(z.read(converter.PROJECT_SETTINGS))
    assert len(settings['flush_volumes_matrix']) == 36
    assert len(settings['filament_adhesiveness_category']) == 6


def test_combined_rebuilds_tool_changes_with_the_chosen_colour(write, run):
    src = write(bambu([[1, 2], [3]], extra_entries={plates.LAYERS: _schedule(1, 4)},
                      colors=PALETTE[:4]))

    out, result = run(src, colors={'4': {'color': '#987654', 'type': 'PLA'}})

    assert result['plates'][0]['used'] == [1, 2, 4]
    assert result['plates'][0]['changes'] == [(1.64, 4)]
    with zipfile.ZipFile(out) as z:
        layer = ET.fromstring(z.read(plates.LAYERS)).find('plate/layer')
        settings = json.loads(z.read(converter.PROJECT_SETTINGS))
    assert (layer.get('extruder'), layer.get('color'), layer.get('top_z')) == \
           ('4', '#987654', '1.64')
    # The tool change only lands on a layer with the source's layer grid
    assert (settings['layer_height'], settings['initial_layer_print_height']) == ('0.16', '0.2')


def test_tool_change_between_layers_is_rejected(write, run):
    src = write(bambu([[1], [2]], extra_entries={plates.LAYERS: _schedule(1, 2, '1.7')}))

    with pytest.raises(converter.ConversionError, match='distinct printable layers'):
        run(src)


def test_custom_layer_gcode_is_not_treated_as_a_tool_change(write, profiles):
    schedule = _schedule(1, 2).replace('tool_change', 'pause')

    info = converter.analyze(write(bambu([[1], [2]], extra_entries={plates.LAYERS: schedule})),
                             profiles)

    assert info['plates'] is None and 'tool changes' in info['plate_check']


def test_exporting_the_same_project_twice_does_not_move_objects_twice(write, profiles,
                                                                      templates, tmp_path):
    src = write(bambu([[1], [2]]))
    with zipfile.ZipFile(src) as z:
        orig = json.loads(z.read(converter.PROJECT_SETTINGS))
        project = plates.read_project(z, orig, 2)
        outputs = []
        for _ in range(2):
            settings = converter.build_settings(templates[False], orig,
                                                [{'color': '#111111', 'type': 'PLA'}] * 2,
                                                profiles, True)
            files = plates.combined_replacements(z, project, settings)
            outputs.append(files[plates.MAIN])
    assert outputs[0] == outputs[1]


# ---------------------------------------------------------------------------
# Separate export
# ---------------------------------------------------------------------------
def test_separate_writes_one_project_per_plate_with_its_own_slots(write, run):
    src = write(bambu([[1, 2, 3], [4, 5, 6]], plate_names={2: 'Saucer section'}))

    out, result = run(src, 'separate', colors={'5': {'color': '#ABCDEF', 'type': 'PETG-HF'}})

    assert result['format'] == 'zip'
    with zipfile.ZipFile(out) as bundle:
        assert sorted(bundle.namelist()) == ['Filament-map.txt', 'Plate-01-U1.3mf',
                                             'Plate-02-Saucer-section.3mf']
        fmap = bundle.read('Filament-map.txt').decode()
        assert 'Bambu 5 -> U1 2 (#ABCDEF PETG-HF)' in fmap
        with inner(bundle, 'Plate-02-Saucer-section.3mf') as second:
            settings = json.loads(second.read(converter.PROJECT_SETTINGS))
            models = ET.fromstring(second.read(plates.MODELS))
            items = build_items(second)
            names = second.namelist()
    assert settings['filament_colour'][:3] == ['#444444FF', '#ABCDEFFF', '#666666FF']
    assert len(settings['filament_colour']) == 4          # padded to the U1's four tools
    assert settings['filament_type'][1] == 'PETG-HF'
    assert len(settings['filament_adhesiveness_category']) == 4
    assert [plates.metas(o)['extruder'] for o in models.findall('object')] == ['1', '2', '3']
    assert [o.get('id') for o in models.findall('object')] == ['4', '5', '6']
    assert plates.metas(models.find('plate'))['plater_id'] == '1'
    # Each plate is centred on the U1 bed, wherever it was in the Bambu grid
    assert items == [(str(i), ['135.5', '136']) for i in (4, 5, 6)]
    assert not any(n.endswith('.gcode') for n in names)


def test_separate_plate_files_convert_cleanly_again(write, run, profiles):
    out, _ = run(write(bambu([[1, 2], [3, 4, 5, 6]])), 'separate')

    with zipfile.ZipFile(out) as bundle, inner(bundle, 'Plate-02-U1.3mf') as again:
        orig = json.loads(again.read(converter.PROJECT_SETTINGS))
        project = plates.read_project(again, orig, len(orig['filament_colour']))
    assert [p.used for p in project.plates] == [[1, 2, 3, 4]]


def test_separate_renumbers_paint_and_keeps_only_this_plates_meshes(write, run):
    comp = ('<object id="{oid}"><components><component p:path="/' + SHARED
            + '" objectid="{ref}"/></components></object>')
    shared = (f'<m:model xmlns:m="{plates.CORE}"><m:resources>'
              '<m:object id="10"><m:mesh><m:triangles><m:triangle paint_color="8"/>'
              '</m:triangles></m:mesh></m:object>'
              '<m:object id="11"><m:mesh><m:triangles><m:triangle paint_color="2C"/>'
              '<m:triangle paint_color="84D"/></m:triangles></m:mesh></m:object>'
              '</m:resources><m:build/></m:model>')
    data = bambu([[1], [3]], colors=PALETTE[:6],
                 main_objects={1: comp.format(oid=1, ref=10), 2: comp.format(oid=2, ref=11)},
                 extra_entries={SHARED: shared})

    out, result = run(write(data), 'separate')

    # Plate 1: object slot 1 + paint slot 2. Plate 2: slot 3 + paint 5 + paint 1/2 (84D)
    assert [p['used'] for p in result['plates']] == [[1, 2], [1, 2, 3, 5]]
    with zipfile.ZipFile(out) as bundle, inner(bundle, 'Plate-02-U1.3mf') as second:
        mesh = second.read(SHARED).decode()
    assert 'id="10"' not in mesh and 'id="11"' in mesh
    # Slot 5 ("2C") becomes U1 slot 4 ("1C"); the split triangle on slots 1 and 2 is kept
    assert 'paint_color="1C"' in mesh and 'paint_color="84D"' in mesh


def test_separate_single_plate_writes_one_compact_3mf(write, run):
    src = write(bambu([[2, 5]], colors=PALETTE[:5]))

    out, result = run(src, 'separate')

    assert result['format'] == '3mf'
    settings = read_settings(open(out, 'rb').read())
    assert settings['filament_colour'] == ['#222222FF', '#555555FF', '#FFFFFFFF', '#FFFFFFFF']


def test_separate_keeps_only_each_plates_tool_changes(write, run):
    src = write(bambu([[1], [2, 3]], extra_entries={plates.LAYERS: _schedule(2, 6)},
                      colors=PALETTE))

    out, _ = run(src, 'separate')

    with zipfile.ZipFile(out) as bundle:
        with inner(bundle, 'Plate-01-U1.3mf') as first:
            assert plates.LAYERS not in first.namelist()
        with inner(bundle, 'Plate-02-U1.3mf') as second:
            root = ET.fromstring(second.read(plates.LAYERS))
    assert root.find('plate/plate_info').get('id') == '1'
    assert root.find('plate/layer').get('extruder') == '3'      # slot 6 -> U1 slot 3


def test_separate_rejects_layer_range_overrides(write, run):
    src = write(bambu([[1], [2]], extra_entries={'Metadata/layer_config_ranges.xml': '<x/>'}))

    with pytest.raises(converter.ConversionError, match='layer-range'):
        run(src, 'separate')


def test_height_profile_follows_its_object(write, run):
    curve = 'object_id=2|0;0.2;0.2;0.16;1;0.1'
    src = write(bambu([[1], [2]], extra_entries={plates.HEIGHTS: curve}))

    out, _ = run(src, 'separate')

    with zipfile.ZipFile(out) as bundle:
        with inner(bundle, 'Plate-01-U1.3mf') as first:
            assert plates.HEIGHTS not in first.namelist()
        with inner(bundle, 'Plate-02-U1.3mf') as second:
            assert second.read(plates.HEIGHTS).decode().split() == [
                'layer_heights_profile_format_version=2', curve]


def test_variable_heights_and_tool_changes_on_one_plate_are_rejected(write, run):
    src = write(bambu([[1], [2]], extra_entries={
        plates.HEIGHTS: 'object_id=1|0;0.2;1;0.16', plates.LAYERS: _schedule(1, 2)}))

    with pytest.raises(converter.ConversionError, match='same plate'):
        run(src)


# ---------------------------------------------------------------------------
# Duplicates
# ---------------------------------------------------------------------------
def _duplicate_project(xy='300 300', **kwargs):
    comp = ('<object id="{oid}"><components><component p:path="/3D/Objects/part.model" '
            'objectid="8" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>')
    part = (f'<model xmlns="{plates.CORE}"><resources><object id="8"><mesh><vertices>'
            '<vertex x="-10" y="-5" z="0"/><vertex x="10" y="-5" z="0"/>'
            '<vertex x="0" y="5" z="0"/></vertices><triangles>'
            '<triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources></model>')
    return bambu(
        [[1]], colors=PALETTE[:2],
        main_objects={1: comp.format(oid=1)},
        extra_entries={'3D/Objects/part.model': part},
        extra_models='<object id="9"><metadata key="extruder" value="1"/></object>',
        extra_items=(f'<item objectid="9" transform="1 0 0 0 1 0 0 0 1 {xy} 0"/>'),
        **kwargs,
    ), comp.format(oid=9)


def test_off_plate_duplicate_is_omitted_and_reported(write, run, profiles):
    data, dup = _duplicate_project()
    data = _replace(data, plates.MAIN, lambda s: s.replace('</resources>', dup + '</resources>'))
    src = write(data)

    assert converter.analyze(src, profiles)['skipped_duplicates'] == ['9']
    for mode in converter.MODES:
        out, result = run(src, mode, out=f'{mode}.3mf')
        assert result['skipped_duplicates'] == ['9']
        with zipfile.ZipFile(out) as z:
            assert [k for k, _ in build_items(z)] == ['1']
            assert '3D/Objects/part.model' in z.namelist()


@pytest.mark.parametrize('xy', ['90 90', '185 90'])
def test_unassigned_object_overlapping_a_plate_blocks_conversion(write, xy):
    data, dup = _duplicate_project(xy)
    data = _replace(data, plates.MAIN, lambda s: s.replace('</resources>', dup + '</resources>'))
    with zipfile.ZipFile(write(data)) as z:
        with pytest.raises(plates.PlateError, match="aren't assigned"):
            plates.read_project(z, json.loads(z.read(converter.PROJECT_SETTINGS)), 2)


def test_unassigned_object_that_is_not_a_duplicate_blocks_conversion(write):
    data, _ = _duplicate_project()
    other = '<object id="9"><mesh/></object>'
    data = _replace(data, plates.MAIN, lambda s: s.replace('</resources>', other + '</resources>'))
    with zipfile.ZipFile(write(data)) as z:
        with pytest.raises(plates.PlateError, match="aren't assigned"):
            plates.read_project(z, json.loads(z.read(converter.PROJECT_SETTINGS)), 2)


# ---------------------------------------------------------------------------
# Paint codec
# ---------------------------------------------------------------------------
def test_paint_renumbering_preserves_split_topology():
    assert plates.parse_paint(b'2C', {5: 1}) == ({5}, b'4')
    assert plates.parse_paint(b'84D', {1: 1, 2: 4}) == ({1, 2}, b'1C4D')
    with pytest.raises(plates.PlateError):
        plates.parse_paint(b'2C', {1: 1})
    with pytest.raises(plates.PlateError):
        plates.parse_paint(b'42C')


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
def test_analyze_route_reports_plates(client):
    res = client.post('/analyze', data={'file': (io.BytesIO(bambu([[1, 2], [3]])), 'Kit.3mf')},
                      content_type='multipart/form-data')

    body = res.get_json()
    assert res.status_code == 200
    assert [p['used'] for p in body['plates']] == [[1, 2], [3]]
    assert body['skipped_duplicates'] == []


def test_convert_route_separate_mode_downloads_a_zip(client):
    res = client.post('/analyze', data={'file': (io.BytesIO(bambu([[1, 2], [3]])), 'My Kit.3mf')},
                      content_type='multipart/form-data')
    sid = res.get_json()['session_id']

    res = client.post('/convert', json={'session_id': sid, 'colors': {}, 'mode': 'separate'})
    body = res.get_json()
    assert res.status_code == 200, body
    assert body['download_url'] == f'/download/{sid}_U1_Ready.zip'
    assert body['download_name'] == 'My Kit-U1.zip'

    dl = client.get(body['download_url'])
    assert dl.status_code == 200
    assert 'Kit-U1.zip' in dl.headers['Content-Disposition']
    with zipfile.ZipFile(io.BytesIO(dl.data)) as bundle:
        assert 'Plate-02-U1.3mf' in bundle.namelist()

    # Converting again as one project replaces the ZIP
    res = client.post('/convert', json={'session_id': sid, 'colors': {}})
    assert res.get_json()['download_url'] == f'/download/{sid}_U1_Ready.3mf'
    assert client.get(f'/download/{sid}_U1_Ready.zip').status_code == 404


def test_convert_route_rejects_unknown_mode_and_plate_over_limit(client):
    res = client.post('/analyze', data={'file': (io.BytesIO(bambu([[1, 2, 3, 4, 5]])), 'a.3mf')},
                      content_type='multipart/form-data')
    body = res.get_json()
    assert body['plates'][0]['over_limit'] is True
    sid = body['session_id']

    assert client.post('/convert', json={'session_id': sid, 'mode': 'x'}).status_code == 400
    res = client.post('/convert', json={'session_id': sid, 'colors': {}})
    assert res.status_code == 400
    assert 'More than four filaments on plate 1' in res.get_json()['error']


def test_download_zip_bundles_separate_exports(client):
    sids = []
    for name in ('a.3mf', 'b.3mf'):
        res = client.post('/analyze', data={'file': (io.BytesIO(bambu([[1], [2]])), name)},
                          content_type='multipart/form-data')
        sids.append(res.get_json()['session_id'])
    res = client.post('/convert-batch', json={
        'sessions': {sid: {'colors': {}} for sid in sids}, 'mode': 'separate'})
    assert res.status_code == 200 and not res.get_json()['errors']

    res = client.post('/download-zip', json={'session_ids': sids})
    with zipfile.ZipFile(io.BytesIO(res.data)) as z:
        assert sorted(z.namelist()) == ['a-U1.zip', 'b-U1.zip']


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _schedule(plate, slot, height='1.64'):
    return ('<custom_gcodes_per_layer><plate><plate_info id="%d"/>'
            '<layer top_z="%s" type="2" extruder="%d" color="#123456" extra="" '
            'gcode="tool_change"/><mode value="MultiAsSingle"/></plate>'
            '</custom_gcodes_per_layer>' % (plate, height, slot))


def _replace(data, name, fn):
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, 'w') as dst:
        for entry in src.namelist():
            content = src.read(entry)
            if entry == name:
                content = fn(content.decode()).encode()
            dst.writestr(entry, content)
    return out.getvalue()
