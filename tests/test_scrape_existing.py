import os
from xml.etree import ElementTree as ET

import pytest
from PIL import Image

from app import services
from app.database.models import Code, MediaLink, ScrapeSourceVideo
from app.services import scrape, scrapeexisting, scrapeinventory
from tests.test_scrape_rebuild import library  # noqa: F401

CODE = 'SONE-725'


def run(library, action, *more, **kwargs):
    groups = scrapeexisting.group_entries([{'path': str(path), 'code': 'WRONG-001'}
                                          for path in (library['source'], *more)])
    return scrapeexisting.run(CODE, groups[CODE], action, **kwargs)


def test_reorganize_preserves_metadata_and_only_exclusive_sidecars(library, monkeypatch):
    monkeypatch.setattr(scrape, '_download', lambda *args: pytest.fail('unexpected network'))
    video, source = library['video'], library['source']
    library['settings'].scrape_file_template = 'new-{number}'
    sub = video.with_suffix('.zh-CN.srt')
    sub.write_bytes(b'subtitle')
    others = [video.parent / name for name in ('SONE-725-C.nfo', 'SONE-725-C.zh.srt', 'poster.jpg')]
    for other in others:
        other.write_bytes(b'other')
    still = video.parent / 'extrafanart' / 'SONE-725-1.jpg'
    still.write_bytes(b'still')
    video.with_suffix('.nfo').write_text('<movie><title>manual</title><poster>SONE-725-poster.jpg</poster></movie>')
    preview = run(library, 'reorganize', dry_run=True)
    assert preview.ok, preview.error
    target, = preview.links
    assert target.name == 'new-SONE-725.mp4'
    assert not target.parent.exists() and video.samefile(source)
    extra = video.with_suffix('.srt')
    extra.write_bytes(b'new')
    assert not run(library, 'reorganize', expected_token=preview.preview_token).ok
    assert video.exists() and not target.exists()
    extra.unlink()
    result = run(library, 'reorganize', expected_token=preview.preview_token)
    assert result.ok and not result.warnings, (result.error, result.warnings)
    assert target.samefile(source) and not video.exists()
    assert all(other.read_bytes() == b'other' for other in others)
    assert target.with_suffix('.zh-CN.srt').read_bytes() == b'subtitle' and not sub.exists()
    assert (target.parent / 'extrafanart/new-SONE-725-1.jpg').read_bytes() == b'still' and not still.exists()
    tree = ET.parse(target.with_suffix('.nfo'))
    assert tree.findtext('poster') == 'new-SONE-725-poster.jpg' and tree.findtext('title') == 'manual'
    with library['db']() as session:
        assert session.get(MediaLink, str(target)).source_path == str(source)
        assert session.get(MediaLink, str(video)) is None
        assert session.get(ScrapeSourceVideo, scrapeinventory.key(source)).links == [str(target)]
    assert run(library, 'reorganize').ok


def test_conflict_and_replaced_source_are_rejected(library):
    target, = run(library, 'reorganize', dry_run=True).links
    target.parent.mkdir(parents=True)
    target.with_suffix('.nfo').write_bytes(b'other')
    assert not run(library, 'reorganize').ok
    assert not target.exists() and library['video'].samefile(library['source'])
    library['source'].unlink()
    library['source'].write_bytes(b'replacement')
    assert not run(library, 'nfo').ok


def test_translation_preserves_custom_tags_and_rolls_back_all_parts(library, monkeypatch):
    second = library['source'].with_name('SONE-725-CD2.mp4')
    second.write_bytes(b'part2')
    video = library['video'].with_name(second.name)
    os.link(second, video)
    with library['db']() as session:
        session.add(MediaLink(code=CODE, link_path=str(video), source_path=str(second)))
        session.get(Code, CODE).cn_title = '已有译文'
        session.commit()
    first = library['video'].with_suffix('.nfo')
    before = first.read_bytes()
    monkeypatch.setattr(services, 'translate_title', lambda _: '')
    assert not run(library, 'translate', second).ok
    monkeypatch.setattr(services, 'translate_title', lambda _: '新译文')
    with monkeypatch.context() as patch:
        write = scrapeexisting.nfo.atomic_write
        def fail_second(path, data):
            if path != first:
                raise OSError('simulated write failure')
            write(path, data)
        patch.setattr(scrapeexisting.nfo, 'atomic_write', fail_second)
        assert not run(library, 'translate', second).ok
    assert first.read_bytes() == before
    with library['db']() as session:
        assert session.get(Code, CODE).cn_title == '已有译文'
    result = run(library, 'translate', second)
    assert result.ok and result.nfo_written == 2, result.error
    assert ET.parse(first).findtext('plot') == '旧简介'
    assert ET.parse(video.with_suffix('.nfo')).findtext('title') == 'SONE-725 新译文 CD2'
    with library['db']() as session:
        assert session.get(Code, CODE).cn_title == '新译文'


def test_nfo_and_watermark_are_independent(library, monkeypatch):
    poster = library['video'].parent / 'SONE-725-poster.jpg'
    before = poster.read_bytes()
    result = run(library, 'nfo')
    assert result.ok and result.nfo_written == 1, result.error
    path = library['video'].with_suffix('.nfo')
    assert '人工保留标题' in ET.parse(path).findtext('title')
    nfo = path.read_bytes()
    assert not run(library, 'watermark').ok
    assert poster.read_bytes() == before
    original = library['tmp'] / 'original.jpg'
    Image.new('RGB', (600, 300), 'red').save(original)
    monkeypatch.setattr(scrapeexisting.imagecache, 'find_cached', lambda *args: original)
    library['settings'].scrape_watermark = {'enabled': True}
    result = run(library, 'watermark')
    assert result.ok and result.images_written == 1, result.error
    marked = poster.read_bytes()
    assert marked != before and run(library, 'watermark').ok
    assert poster.read_bytes() == marked and path.read_bytes() == nfo
