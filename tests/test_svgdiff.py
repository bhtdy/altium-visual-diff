from altium_visual_diff.svgdiff import diff_svg

OLD = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><g id="scene">
<g id="layer-TOP"><line id="a-1" data-element-key="k1" x1="0" y1="0" x2="1" y2="1" stroke="red"/>
<line id="a-2" data-element-key="k2" x1="2" y1="2" x2="3" y2="3" stroke="red"/></g></g></svg>"""

NEW = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 12 10"><g id="scene">
<g id="layer-TOP"><line id="a-7" data-element-key="k7" x1="0" y1="0" x2="1" y2="1" stroke="red"/>
<line id="a-8" x1="5" y1="5" x2="6" y2="6" stroke="red"/></g></g></svg>"""


def test_ignores_renumbered_ids_and_classifies_elements():
    svg, stats = diff_svg(OLD, NEW)
    assert (stats.same, stats.added, stats.removed) == (1, 1, 1)
    assert svg.count("gad-same") == 1 and svg.count("gad-add") == 1 and svg.count("gad-rem") == 1
    assert 'viewBox="0 0 12 10"' in svg


def test_removed_elements_land_in_original_layer_group():
    svg, _ = diff_svg(OLD, NEW)
    layer = svg[svg.index('id="layer-TOP"'):]
    assert layer.index("gad-rem") < layer.index("</g>")


def test_added_and_deleted_files():
    added, stats = diff_svg(None, NEW)
    assert (stats.added, stats.removed) == (2, 0) and "gad-add" in added
    deleted, stats = diff_svg(OLD, None)
    assert (stats.added, stats.removed) == (0, 2) and "gad-rem" in deleted


def test_identical_documents_have_no_changes():
    _, stats = diff_svg(OLD, OLD)
    assert (stats.added, stats.removed, stats.same) == (0, 0, 2)


def test_black_fallback_fills_take_the_layer_colour():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><g id="scene">'
        '<g id="layer-TOP" data-color="#FF0000"><path d="M0 0L1 1L1 0Z" fill="#000000" stroke="none"/>'
        '<path d="M2 2L3 3L3 2Z" fill="#FF0000" stroke="none"/></g>'
        '<g id="board-outline"><path d="M0 0" fill="none" stroke="#000000"/></g></g></svg>'
    )
    out, _ = diff_svg(svg, svg)
    assert 'fill="#000000"' not in out.split('id="board-outline"')[0]
    assert out.count('fill="#FF0000"') == 2
    assert 'stroke="#000000"' in out  # outside any coloured layer: untouched


def _png_href(level: int, color=(10, 20, 30)) -> str:
    import base64
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, "PNG", compress_level=level)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _image_svg(href: str) -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 10 10"><g id="scene"><image x="0" y="0" width="8" height="8" xlink:href="{href}"/></g></svg>'


def test_reencoded_identical_image_is_not_a_change():
    _, stats = diff_svg(_image_svg(_png_href(0)), _image_svg(_png_href(9)))
    assert (stats.added, stats.removed, stats.same) == (0, 0, 1)


def test_different_image_pixels_are_a_change():
    _, stats = diff_svg(_image_svg(_png_href(9)), _image_svg(_png_href(9, (200, 0, 0))))
    assert (stats.added, stats.removed) == (1, 1)


def test_polygon_pour_elements_keep_their_polygon_tag_so_the_viewer_can_hide_them():
    tag = lambda svg: svg.replace("<line ", '<line data-polygon="3" data-layer-id="1" ')
    svg, _ = diff_svg(tag(OLD), tag(NEW))
    assert svg.count('data-polygon="3"') == 3 and "data-layer-id" not in svg


def test_a_layer_that_only_one_side_has_is_still_a_layer_of_the_diff():
    old = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><g id="scene">
<g id="layer-TOP" data-layer-name="TOP"><line x1="0" y1="0" x2="1" y2="1" stroke="red"/></g>
<g id="layer-MECH9" data-layer-name="MECH9" data-color="#ff0000"><line x1="5" y1="5" x2="6" y2="6" stroke="red"/></g></g></svg>"""
    new = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><g id="scene">
<g id="layer-TOP" data-layer-name="TOP"><line x1="0" y1="0" x2="1" y2="1" stroke="red"/></g>
<g id="layer-MECH12" data-layer-name="MECH12"><line x1="7" y1="7" x2="8" y2="8" stroke="red"/></g></g></svg>"""
    svg, stats = diff_svg(old, new)
    assert (stats.added, stats.removed) == (1, 1)
    removed_layer = svg[svg.index('id="layer-MECH9"'):]
    assert 'data-layer-name="MECH9"' in removed_layer and "gad-rem" in removed_layer.split("</g>")[0]
    assert 'data-layer-name="MECH12"' in svg


def test_a_removed_schematic_component_keeps_its_designator_group():
    old = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><g id="scene">
<g id="KEEP" data-designator="R1"><line x1="0" y1="0" x2="1" y2="1" stroke="red"/></g>
<g id="GONE" data-designator="R2"><line x1="5" y1="5" x2="6" y2="6" stroke="red"/></g></g></svg>"""
    new = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><g id="scene">
<g id="KEEP" data-designator="R1"><line x1="0" y1="0" x2="1" y2="1" stroke="red"/></g></g></svg>"""
    svg, stats = diff_svg(old, new)
    assert stats.removed == 1
    gone = svg[svg.index('data-designator="R2"'):]
    assert "gad-rem" in gone.split("</g>")[0]
