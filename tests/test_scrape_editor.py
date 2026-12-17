import base64
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image

from app.api.endpoints.scrape import (
    ArtifactRequest, ArtifactSaveRequest, artifact_state, save_artifact, subtitle_candidates,
)
from app.database.models import MediaLink
from app.modules.subtitle import SubtitleItem
from app.services import scrapeeditor
from tests.test_scrape_rebuild import library  # noqa: F401

TEXT = '1\n00:00:01,000 --> 00:00:03,000\n字幕预览\n'


def request(video, kind='subtitle'):
    return ArtifactRequest(link_path=str(video), code='SONE-725', kind=kind)


def write(body, state, content=TEXT, **kwargs):
    return save_artifact(ArtifactSaveRequest(**body.model_dump(), revision=state['revision'],
        content=content, suffix='.srt', **kwargs))['data']


def test_search_upload_and_save_single_part(library, monkeypatch):
    video = library['video'].with_name('SONE-725-CD2.mp4')
    source = library['source'].with_name(video.name)
    source.write_bytes(b'part2')
    os.link(source, video)
    with library['db']() as session:
        session.add(MediaLink(link_path=str(video), source_path=str(source), code='SONE-725'))
        session.commit()
    seen = []

    def site(key):
        seen.append(key)
        return SimpleNamespace(search=lambda code, part: SubtitleItem(code=code, content=TEXT + str(part)))

    monkeypatch.setattr(scrapeeditor.sources, '_build', site)
    body = request(video)
    state = artifact_state(body)['data']
    found = subtitle_candidates(body)['data']
    assert seen == ['subtitlelocal'] and found['items'][0]['content'].endswith('2')
    target = video.with_suffix('.zh-CN.srt')
    assert not target.exists()
    saved = write(body, state)
    assert target.read_text(encoding='utf-8') == TEXT
    assert not library['video'].with_suffix('.zh-CN.srt').exists()
    assert artifact_state(body)['data']['items'][0]['content'] == TEXT
    with library['db']() as session:
        assert session.get(MediaLink, str(video)).has_subtitle
    with pytest.raises(HTTPException):
        write(body, saved)
    target.write_bytes(b'manual change')
    with pytest.raises(HTTPException):
        write(body, saved, overwrite=True)
    assert target.read_bytes() == b'manual change'


def test_poster_preserves_other_artwork_and_nfo(library):
    video = library['video']
    body = request(video, 'poster')
    state = artifact_state(body)['data']
    assert state['poster']
    keep = [video.with_suffix('.nfo'), video.with_name('SONE-725-fanart.jpg'), library['source']]
    before = [path.read_bytes() for path in keep]
    photo = library['tmp'] / 'sample.png'
    Image.new('RGB', (120, 180), 'orange').save(photo)
    data = base64.b64encode(photo.read_bytes()).decode('ascii')
    for content, overwrite in ((data, False), ('not an image', True)):
        with pytest.raises(HTTPException):
            write(body, state, content, overwrite=overwrite)
    result = write(body, state, data, overwrite=True)
    with Image.open(video.parent / result['saved']) as image:
        assert image.size == (120, 180) and image.format == 'JPEG'
    assert artifact_state(body)['data']['poster'] != state['poster']
    assert [path.read_bytes() for path in keep] == before


def test_editor_rejects_unregistered_replaced_or_invalid(library):
    with pytest.raises(HTTPException):
        artifact_state(request(library['source']))
    body = request(library['video'])
    state = artifact_state(body)['data']
    with pytest.raises(HTTPException):
        write(body, state, '<html>failed</html>')
    library['video'].unlink()
    library['video'].write_bytes(b'other video')
    with pytest.raises(HTTPException):
        write(body, state, overwrite=True)
    assert not library['video'].with_suffix('.zh-CN.srt').exists()
