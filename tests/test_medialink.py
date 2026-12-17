"""媒体联动：硬链接反查、刮削登记、删除联动、webhook 端点。"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.database.models import History, MediaLink
from app.database.session import session_scope
from app.services import medialink


@pytest.fixture
def configure():
    """直接改写已加载的 Settings。

    不能用 monkeypatch.setenv：load_settings() 会 load_dotenv(override=True)，
    .env.example 里的空值会把环境变量覆盖掉。
    """
    settings = get_settings()
    original = {
        key: getattr(settings, key)
        for key in (
            "medialink_library_path",
            "medialink_scrape_dir",
            "medialink_delete_enabled",
            "medialink_webhook_token",
            "medialink_collection_guard",
            "medialink_feature_min_mb",
        )
    }

    def _apply(**kwargs):
        for key, value in kwargs.items():
            setattr(settings, key, value)

    yield _apply
    for key, value in original.items():
        setattr(settings, key, value)


@pytest.fixture
def linked(tmp_path, configure):
    """造一份源文件 + 媒体库硬链接，并把库目录指向 tmp。"""
    source_dir = tmp_path / "downloads"
    library = tmp_path / "library" / "ABS-001"
    source_dir.mkdir(parents=True)
    library.mkdir(parents=True)

    source = source_dir / "abs-001-C.mp4"
    source.write_bytes(b"x" * 1024)
    link = library / "ABS-001.mp4"
    os.link(source, link)

    configure(
        medialink_library_path=str(tmp_path / "library"),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )
    return source, link


@pytest.fixture(autouse=True)
def clean_tables():
    """建表并在每个用例前后清掉关联表与历史，避免相互污染。"""
    from app.database.base import DBBase
    from app.database.session import engine

    DBBase.metadata.create_all(engine)

    def _clear():
        with session_scope() as session:
            for row in session.query(MediaLink).all():
                session.delete(row)
            # 清全部 History：用例里的番号不止 ABS-*（IPX/SNIS/FSTU 等），
            # 只清 ABS-% 会让残留的 hash 污染后面用例的反查结果
            for row in session.query(History).all():
                session.delete(row)
    _clear()
    yield
    _clear()


# ----------------------------------------------------------------------
def test_find_hardlinks_matches_by_inode(linked):
    source, link = linked
    found = medialink.find_hardlinks(str(source))
    assert str(link) in found


def test_find_hardlinks_skips_when_no_link(tmp_path, configure):
    """没有硬链接的文件（st_nlink=1）不该触发扫库。"""
    library = tmp_path / "library"
    library.mkdir()
    lone = tmp_path / "lone.mp4"
    lone.write_bytes(b"z")
    configure(medialink_library_path=str(library))

    assert medialink.find_hardlinks(str(lone)) == []


def test_find_hardlinks_without_library_config(tmp_path, configure):
    configure(medialink_library_path="")
    assert medialink.find_hardlinks(str(tmp_path / "any.mp4")) == []


def test_register_scrape_persists(linked):
    source, link = linked
    links = medialink.register_scrape("ABS-001", str(source))

    assert links == [str(link)]
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        assert row is not None
        assert row.code == "ABS-001"
        assert row.source_path == str(source)
        assert row.inode


def test_register_scrape_rejects_mismatched_link_path(linked, tmp_path):
    """webhook 给的 link_path 若不是同一份数据，必须丢弃而不是照存。"""
    source, link = linked
    fake = tmp_path / "library" / "ABS-001" / "wrong.mp4"
    fake.write_bytes(b"different content")

    links = medialink.register_scrape("ABS-001", str(source), str(fake))

    assert str(fake) not in links
    assert str(link) in links


def test_register_scrape_requires_code_and_path():
    assert medialink.register_scrape("", "/some/path.mp4") == []
    assert medialink.register_scrape("ABS-001", "") == []


# ----------------------------------------------------------------------
def test_delete_collects_all_torrents_for_transcoded(linked):
    """转种：同一文件多个种子，必须全部反查出来。"""
    source, link = linked
    medialink.register_scrape("ABS-001", str(source))
    with session_scope() as session:
        session.add(History(hash="a" * 40, code="ABS-001", save_path=str(source)))
        session.add(History(hash="b" * 40, code="ABS-001", save_path=str(source)))

    result = medialink.handle_media_deleted(link_path=str(link), dry_run=True)

    assert sorted(result.torrents_deleted) == ["a" * 40, "b" * 40]
    assert result.dry_run is True
    # 演练不能动文件
    assert source.exists() and link.exists()


def test_delete_removes_files_and_records(linked):
    source, link = linked
    medialink.register_scrape("ABS-001", str(source))

    result = medialink.handle_media_deleted(link_path=str(link))

    assert not source.exists()
    assert not link.exists()
    assert str(source) in result.files_deleted
    assert str(link) in result.files_deleted
    with session_scope() as session:
        assert session.get(MediaLink, str(link)) is None


def test_delete_clears_history_so_resubscribe_works(linked, monkeypatch):
    """删除后必须清 history，否则订阅任务会以为已下载而跳过。"""
    source, link = linked
    medialink.register_scrape("ABS-001", str(source))
    with session_scope() as session:
        session.add(History(hash="c" * 40, code="ABS-001", save_path=str(source)))

    class FakeClient:
        def delete_torrent(self, hashes, delete_files=False):
            return list(hashes)

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": FakeClient())

    result = medialink.handle_media_deleted(link_path=str(link))

    assert "c" * 40 in result.torrents_deleted
    with session_scope() as session:
        assert session.get(History, "c" * 40) is None


def test_history_cleared_when_torrent_already_gone(linked, monkeypatch):
    """种子早已不在下载器里时，History 照样要清掉。

    现场踩到的就是这个：种子被手动删过，联动删除时 delete_torrent 返回空表
    （qb 对不存在的 hash 直接 `if not hit: return []`），于是 torrents_deleted
    是空的，一行 History 都没清 —— 文件、刮削附属、目录全删干净了，只剩
    History 留着，这个番号从此再也下不下来，重下一律报「已下载过，跳过」。

    日志长这样：
        qBittorrent 中已无这些种子，跳过: 710b3148..., 732b39f8...
        联动删除完成 —— 种子 0，文件 1，刮削附属 5，目录 1
    """
    source, link = linked
    medialink.register_scrape("ABS-001", str(source))
    with session_scope() as session:
        session.add(History(hash="g" * 40, code="ABS-001", save_path=str(source)))

    class GoneClient:
        """种子已不在下载器里 —— 照 qb 的真实行为返回空表。"""

        def delete_torrent(self, hashes, delete_files=False):
            return []

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": GoneClient())

    result = medialink.handle_media_deleted(link_path=str(link))

    # 下载器确实什么都没删，这个如实反映
    assert result.torrents_deleted == []
    # 但关联已经结束，History 必须清掉，否则重新订阅会被跳过
    with session_scope() as session:
        assert session.get(History, "g" * 40) is None


def test_delete_without_record_does_nothing(linked, tmp_path):
    """找不到关联记录时绝不能删任何东西。"""
    source, link = linked

    result = medialink.handle_media_deleted(link_path=str(tmp_path / "unknown.mp4"))

    assert result.files_deleted == []
    assert result.errors
    assert source.exists() and link.exists()


def test_delete_disabled_falls_back_to_dry_run(linked, configure):
    """开关关闭时只记录不删。"""
    source, link = linked
    medialink.register_scrape("ABS-001", str(source))
    configure(medialink_delete_enabled=False)

    result = medialink.handle_media_deleted(link_path=str(link))

    assert result.dry_run is True
    assert source.exists() and link.exists()


def test_delete_matches_by_filename_when_path_differs(linked):
    """Emby 报的路径分隔符可能与登记时不同，需按文件名兜底匹配。"""
    source, link = linked
    medialink.register_scrape("ABS-001", str(source))

    odd_path = str(link).replace("\\", "/") + ""
    # 构造一个精确匹配不到但文件名相同的路径
    result = medialink.handle_media_deleted(
        link_path="/mnt/media/ABS-001/" + Path(link).name, dry_run=True
    )

    assert result.code == "ABS-001"
    assert str(link) in result.links_deleted
    assert odd_path  # 保留变量说明意图


def test_unmatched_link_path_does_not_fall_back_to_code(linked):
    """广告条目的删除事件不能连坐正片。

    种子里夹带的引流视频也会被媒体服务器扫成条目，它的 Name 里往往带着
    同一个番号。删掉那个广告条目时若退回按 code 查，命中的是正片记录，
    整部片的种子和正片就被一起带走了（SNOS-183 实际发生过）。
    """
    source, link = linked
    medialink.register_scrape("ABS-001", str(source))

    # 番号对得上，但路径是种子里那个广告视频 —— 库里没有它的关联记录
    result = medialink.handle_media_deleted(
        link_path="/mnt/media/ABS-001/台湾uu美少女直播.mp4",
        code="ABS-001",
        dry_run=True,
    )

    assert result.links_deleted == [], "不该命中正片的记录"
    assert result.errors
    assert source.exists() and link.exists()


def test_code_only_still_works(linked):
    """没给 link_path 时按 code 查是调用方的明确意图，保持可用。"""
    source, link = linked
    medialink.register_scrape("ABS-001", str(source))

    result = medialink.handle_media_deleted(code="ABS-001", dry_run=True)

    assert str(link) in result.links_deleted


# ----------------------------------------------------------------------
# 刮削附属文件与空目录清理
# ----------------------------------------------------------------------
def test_delete_removes_sidecars_and_empty_dirs(linked):
    """nfo / 海报 / 字幕 / extrafanart 跟着影片一起删，番号目录随后清掉。"""
    source, link = linked
    folder = link.parent

    nfo = folder / "ABS-001.nfo"
    poster = folder / "ABS-001-poster.jpg"
    subtitle = folder / "ABS-001.zh.srt"
    dir_poster = folder / "poster.jpg"
    extrafanart = folder / "extrafanart"
    for f in (nfo, poster, subtitle, dir_poster):
        f.write_bytes(b"meta")
    extrafanart.mkdir()
    (extrafanart / "fanart1.jpg").write_bytes(b"img")

    medialink.register_scrape("ABS-001", str(source))
    result = medialink.handle_media_deleted(link_path=str(link))

    for f in (nfo, poster, subtitle, dir_poster):
        assert not f.exists(), f
    assert not extrafanart.exists()
    # 番号目录空了，应被清掉；媒体库根目录必须保留
    assert not folder.exists()
    assert folder.parent.exists()
    assert str(folder) in result.dirs_deleted
    assert not result.errors


def test_delete_prunes_nested_empty_dirs_up_to_library_root(linked, configure):
    """演员/厂牌等中间层空了要继续往上删，但根目录永远保留。"""
    source, _link = linked
    library = Path(get_settings().medialink_library_path)
    nested = library / "女优A" / "厂牌B" / "ABS-002"
    nested.mkdir(parents=True)

    link2 = nested / "ABS-002.mp4"
    os.link(source, link2)
    (nested / "ABS-002.nfo").write_bytes(b"meta")

    medialink.register_scrape("ABS-002", str(source), str(link2))
    medialink.handle_media_deleted(link_path=str(link2))

    assert not nested.exists()
    assert not (library / "女优A" / "厂牌B").exists()
    assert not (library / "女优A").exists()
    assert library.exists(), "媒体库根目录不能被删掉"


def test_delete_keeps_shared_dir_with_other_video(linked):
    """同目录还有别的影片时，目录级 poster.jpg 和目录本身都要留着。"""
    source, link = linked
    folder = link.parent

    other = folder / "ABS-999.mp4"
    other.write_bytes(b"another movie")
    dir_poster = folder / "poster.jpg"
    dir_poster.write_bytes(b"shared")
    own_nfo = folder / "ABS-001.nfo"
    own_nfo.write_bytes(b"meta")

    medialink.register_scrape("ABS-001", str(source))
    medialink.handle_media_deleted(link_path=str(link))

    assert not own_nfo.exists(), "自己的 nfo 该删"
    assert dir_poster.exists(), "共用的目录级封面不能删"
    assert other.exists()
    assert folder.exists()


def test_delete_never_touches_paths_outside_library(linked, configure, tmp_path):
    """硬链接落在媒体库之外时，不清附属也不删目录。"""
    source, _link = linked
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    stray = outside / "ABS-003.mp4"
    os.link(source, stray)
    stray_nfo = outside / "ABS-003.nfo"
    stray_nfo.write_bytes(b"meta")

    medialink.register_scrape("ABS-003", str(source), str(stray))
    medialink.handle_media_deleted(link_path=str(stray))

    assert not stray.exists(), "影片本身仍然要删"
    assert stray_nfo.exists(), "库外的附属文件不能碰"
    assert outside.exists()


def test_dry_run_previews_sidecars_without_deleting(linked):
    """演练要报出附属文件和会空掉的目录，但一个都不能真删。"""
    source, link = linked
    folder = link.parent
    nfo = folder / "ABS-001.nfo"
    nfo.write_bytes(b"meta")

    medialink.register_scrape("ABS-001", str(source))
    result = medialink.handle_media_deleted(link_path=str(link), dry_run=True)

    assert str(nfo) in result.sidecars_deleted
    assert str(folder) in result.dirs_deleted
    assert nfo.exists() and link.exists() and folder.exists()


def test_sidecar_prefix_match_does_not_hit_other_codes(linked):
    """前缀匹配不能误伤番号相近的另一部片子。"""
    source, link = linked
    folder = link.parent
    # ABS-001 与 ABS-0011 前缀相同，后者的 nfo 不能被带走
    neighbour = folder / "ABS-0011.mp4"
    neighbour.write_bytes(b"other movie")
    neighbour_nfo = folder / "ABS-0011.nfo"
    neighbour_nfo.write_bytes(b"meta")

    medialink.register_scrape("ABS-001", str(source))
    medialink.handle_media_deleted(link_path=str(link))

    assert neighbour.exists()
    assert neighbour_nfo.exists(), "ABS-0011 的 nfo 不该被 ABS-001 带走"


# ----------------------------------------------------------------------
# 种子关联删除：文件清单由下载器给出
# ----------------------------------------------------------------------
@pytest.fixture
def fake_client(monkeypatch):
    """注入一个假下载器，可指定它汇报的种子文件清单。"""
    import app.modules.downloadclient as dc

    def _install(files: list[str]):
        class FakeClient:
            def delete_torrent(self, hashes, delete_files=False):
                return list(hashes)

            def list_torrent_files(self, hashes):
                return list(files)

        monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
        monkeypatch.setattr(dc, "get_download_client", lambda name="": FakeClient())

    return _install


def test_delete_removes_all_files_reported_by_torrent(linked, fake_client, tmp_path):
    """种子里的样品图、说明 txt 等一并删掉，不只删影片。"""
    source, link = linked
    task_dir = source.parent / "[厂牌]ABS-001[1080p]"
    task_dir.mkdir()
    movie = task_dir / "ABS-001.mp4"
    movie.write_bytes(b"movie")
    sample = task_dir / "sample.jpg"
    sample.write_bytes(b"img")
    readme = task_dir / "说明.txt"
    readme.write_bytes(b"text")

    fake_client([str(movie), str(sample), str(readme)])
    with session_scope() as session:
        session.add(History(hash="d" * 40, code="ABS-001", save_path=str(movie)))
    medialink.register_scrape("ABS-001", str(source))

    result = medialink.handle_media_deleted(link_path=str(link))

    for f in (movie, sample, readme):
        assert not f.exists(), f
    assert str(sample) in result.files_deleted
    # 任务目录空了要清掉，但下载根目录必须留着
    assert not task_dir.exists()
    assert source.parent.exists()


def _install_client(monkeypatch, files: list[str]):
    """注入汇报指定文件清单的假下载器。"""
    class FakeClient:
        def delete_torrent(self, hashes, delete_files=False):
            return list(hashes)

        def list_torrent_files(self, hashes):
            return list(files)

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": FakeClient())


def _make_collection(root, codes, size_mb=150):
    """造一个合集种子的目录结构：每部片一个番号目录，各带 nfo/poster。

    仿真实数据（Arina Hashimoto S1 FHD Video Collection：306 文件 / 51 部片）。
    """
    made = {}
    for code in codes:
        d = root / code
        d.mkdir(parents=True)
        movie = d / f"{code}.mp4"
        # 稀疏写：只 seek 到目标大小再写 1 字节，避免真占几百 MB 磁盘
        with open(movie, "wb") as fh:
            fh.seek(size_mb * 1024 * 1024)
            fh.write(b"M")
        nfo = d / f"{code}.nfo"
        nfo.write_bytes(b"meta")
        poster = d / f"{code}-poster.jpg"
        poster.write_bytes(b"img")
        made[code] = (movie, nfo, poster)
    return made


def test_collection_torrent_only_deletes_registered_movie(
    tmp_path, configure, monkeypatch
):
    """合集种子：删一部片不能连带删掉同种子里的其余影片。

    对应线上那个 306 文件 / 51 部片的种子。删 IPX-219 时只该动 IPX-219/ 下的
    文件，其余 50 部必须完好。
    """
    download = tmp_path / "downloads" / "Collection"
    library = tmp_path / "library"
    (library / "IPX-219").mkdir(parents=True)

    made = _make_collection(download, ["IPX-219", "SNIS-632", "SSNI-100"])
    source = made["IPX-219"][0]
    link = library / "IPX-219" / "IPX-219.mp4"
    os.link(source, link)

    configure(
        medialink_library_path=str(library),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )

    all_files = [str(p) for trio in made.values() for p in trio]
    _install_client(monkeypatch, all_files)
    with session_scope() as session:
        session.add(History(hash="C" * 40, code="IPX-219", save_path=str(source)))
    medialink.register_scrape("IPX-219", str(source), str(link))

    result = medialink.handle_media_deleted(link_path=str(link))

    # 登记的那部及其同目录附属：删掉
    for p in made["IPX-219"]:
        assert not p.exists(), f"该删的没删: {p}"
    # 其余影片：一个都不能少
    for code in ("SNIS-632", "SSNI-100"):
        for p in made[code]:
            assert p.exists(), f"误删了别的影片的文件: {p}"
    assert not result.errors


def test_single_movie_torrent_still_deletes_whole_payload(
    tmp_path, configure, monkeypatch
):
    """只有一部正片的种子照旧整包删 —— 样品图、说明 txt 正是想删的。

    合集保护不能把普通种子也收窄了，否则会留下一堆垃圾文件。
    """
    download = tmp_path / "downloads" / "[厂牌]ABS-001[1080p]"
    download.mkdir(parents=True)
    library = tmp_path / "library" / "ABS-001"
    library.mkdir(parents=True)

    movie = download / "ABS-001.mp4"
    with open(movie, "wb") as fh:
        fh.seek(150 * 1024 * 1024); fh.write(b"M")
    # 预告片：视频扩展名但远小于门槛，不该被数成第二部正片
    trailer = download / "trailer.mp4"
    trailer.write_bytes(b"t" * 1024)
    sample = download / "sample.jpg"
    sample.write_bytes(b"img")
    readme = download / "说明.txt"
    readme.write_bytes(b"text")

    link = library / "ABS-001.mp4"
    os.link(movie, link)
    configure(
        medialink_library_path=str(tmp_path / "library"),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )

    _install_client(monkeypatch, [str(movie), str(trailer), str(sample), str(readme)])
    with session_scope() as session:
        session.add(History(hash="S" * 40, code="ABS-001", save_path=str(movie)))
    medialink.register_scrape("ABS-001", str(movie), str(link))

    medialink.handle_media_deleted(link_path=str(link))

    for p in (movie, trailer, sample, readme):
        assert not p.exists(), f"单片种子应整包删除，残留: {p}"


def test_flat_download_root_torrent_unaffected_by_guard(
    tmp_path, configure, monkeypatch
):
    """单文件种子平铺在下载根目录时，不能因为「同目录」而牵连邻居。

    线上有 572 个单文件种子全部躺在 /volume3/h_video/Download/日本AV 下，
    按目录划边界会圈到整个目录 —— 这里确认走的不是那条路。
    """
    download = tmp_path / "downloads" / "日本AV"
    download.mkdir(parents=True)
    library = tmp_path / "library" / "FSTU-008"
    library.mkdir(parents=True)

    mine = download / "FSTU-008.mp4"
    with open(mine, "wb") as fh:
        fh.seek(150 * 1024 * 1024); fh.write(b"M")
    # 同目录里的邻居，属于另外的种子
    neighbours = []
    for i in range(3):
        n = download / f"OTHER-{i:03d}.mp4"
        with open(n, "wb") as fh:
            fh.seek(150 * 1024 * 1024); fh.write(b"N")
        neighbours.append(n)

    link = library / "FSTU-008.mp4"
    os.link(mine, link)
    configure(
        medialink_library_path=str(tmp_path / "library"),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )

    # 这个种子只含自己那一个文件
    _install_client(monkeypatch, [str(mine)])
    with session_scope() as session:
        session.add(History(hash="F" * 40, code="FSTU-008", save_path=str(mine)))
    medialink.register_scrape("FSTU-008", str(mine), str(link))

    medialink.handle_media_deleted(link_path=str(link))

    assert not mine.exists()
    for n in neighbours:
        assert n.exists(), f"误删了同目录里别的种子的文件: {n}"
    assert download.exists(), "下载目录不能被删"


def test_collection_torrent_kept_seeding_and_files_unwanted(
    tmp_path, configure, monkeypatch
):
    """合集种子不能整个删掉 —— 否则其余几十部片全都停止做种。

    正确做法：种子留着，只把这部片的文件在下载器里标记为不需要。不标记的话
    下载器发现文件缺失会重新下回来。
    """
    download = tmp_path / "downloads" / "Collection"
    library = tmp_path / "library"
    (library / "IPX-219").mkdir(parents=True)

    made = _make_collection(download, ["IPX-219", "SNIS-632"])
    source = made["IPX-219"][0]
    link = library / "IPX-219" / "IPX-219.mp4"
    os.link(source, link)
    configure(
        medialink_library_path=str(library),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )

    all_files = [str(p) for trio in made.values() for p in trio]
    deleted_hashes, unwanted = [], []

    class Client:
        def delete_torrent(self, hashes, delete_files=False):
            deleted_hashes.extend(hashes)
            return list(hashes)

        def list_torrent_files(self, hashes):
            return list(all_files)

        def unwant_torrent_files(self, torrent_hash, paths):
            unwanted.append((torrent_hash, sorted(paths)))
            return len(paths), len(paths)

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": Client())

    with session_scope() as session:
        session.add(History(hash="K" * 40, code="IPX-219", save_path=str(source)))
    medialink.register_scrape("IPX-219", str(source), str(link))

    result = medialink.handle_media_deleted(link_path=str(link))

    assert deleted_hashes == [], "合集种子被整个删掉了，其余影片会停止做种"
    assert result.torrents_kept == ["K" * 40]
    # 只标记这部片的文件，不能把别人的也标记掉
    assert len(unwanted) == 1
    marked_hash, marked_paths = unwanted[0]
    assert marked_hash == "K" * 40
    assert marked_paths == sorted(str(p) for p in made["IPX-219"])
    # 这部片没了，History 行要清掉，否则重新订阅会被当成已下载而跳过
    with session_scope() as session:
        assert session.get(History, "K" * 40) is None


def test_collection_torrent_deleted_when_nothing_left_wanted(
    tmp_path, configure, monkeypatch
):
    """合集里的片子被逐部删完后，种子成了空壳，要把它删掉。

    留着既做不了种，又白占一个任务位。
    """
    download = tmp_path / "downloads" / "Collection"
    library = tmp_path / "library"
    (library / "IPX-219").mkdir(parents=True)

    made = _make_collection(download, ["IPX-219", "SNIS-632"])
    source = made["IPX-219"][0]
    link = library / "IPX-219" / "IPX-219.mp4"
    os.link(source, link)
    configure(
        medialink_library_path=str(library),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )

    all_files = [str(p) for trio in made.values() for p in trio]
    deleted_hashes = []

    class Client:
        def delete_torrent(self, hashes, delete_files=False):
            deleted_hashes.extend(hashes)
            return list(hashes)

        def list_torrent_files(self, hashes):
            return list(all_files)

        def unwant_torrent_files(self, torrent_hash, paths):
            # 汇报「标记成功，但已经没有仍需要的文件了」
            return len(paths), 0

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": Client())

    with session_scope() as session:
        session.add(History(hash="E" * 40, code="IPX-219", save_path=str(source)))
    medialink.register_scrape("IPX-219", str(source), str(link))

    result = medialink.handle_media_deleted(link_path=str(link))

    assert deleted_hashes == ["E" * 40], "空壳种子没被删掉"
    assert result.torrents_deleted == ["E" * 40]
    assert result.torrents_kept == [], "已删掉的种子不该同时算作保留"


def test_single_movie_torrent_is_deleted_not_unwanted(
    tmp_path, configure, monkeypatch
):
    """单片种子照旧整个删掉 —— 没有别的影片需要它继续做种。"""
    download = tmp_path / "downloads" / "task"
    download.mkdir(parents=True)
    library = tmp_path / "library" / "ABS-001"
    library.mkdir(parents=True)

    movie = download / "ABS-001.mp4"
    with open(movie, "wb") as fh:
        fh.seek(150 * 1024 * 1024); fh.write(b"M")
    link = library / "ABS-001.mp4"
    os.link(movie, link)
    configure(
        medialink_library_path=str(tmp_path / "library"),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )

    deleted_hashes, unwanted = [], []

    class Client:
        def delete_torrent(self, hashes, delete_files=False):
            deleted_hashes.extend(hashes)
            return list(hashes)

        def list_torrent_files(self, hashes):
            return [str(movie)]

        def unwant_torrent_files(self, torrent_hash, paths):
            unwanted.append(torrent_hash)
            return len(paths), len(paths)

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": Client())

    with session_scope() as session:
        session.add(History(hash="Z" * 40, code="ABS-001", save_path=str(movie)))
    medialink.register_scrape("ABS-001", str(movie), str(link))

    result = medialink.handle_media_deleted(link_path=str(link))

    assert deleted_hashes == ["Z" * 40]
    assert unwanted == [], "单片种子不该走标记路径"
    assert result.torrents_kept == []


def test_client_without_unwant_support_does_not_crash(
    tmp_path, configure, monkeypatch
):
    """迅雷等未实现标记接口的下载器要能跳过，不能抛异常。"""
    download = tmp_path / "downloads" / "Collection"
    library = tmp_path / "library"
    (library / "IPX-219").mkdir(parents=True)

    made = _make_collection(download, ["IPX-219", "SNIS-632"])
    source = made["IPX-219"][0]
    link = library / "IPX-219" / "IPX-219.mp4"
    os.link(source, link)
    configure(
        medialink_library_path=str(library),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )

    all_files = [str(p) for trio in made.values() for p in trio]

    class LegacyClient:
        def delete_torrent(self, hashes, delete_files=False):
            return list(hashes)

        def list_torrent_files(self, hashes):
            return list(all_files)
        # 故意不实现 unwant_torrent_files

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["thunder"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": LegacyClient())

    with session_scope() as session:
        session.add(History(hash="L" * 40, code="IPX-219", save_path=str(source)))
    medialink.register_scrape("IPX-219", str(source), str(link))

    result = medialink.handle_media_deleted(link_path=str(link))

    # 标记不了也不能删掉整个种子，更不能连带删别的影片
    assert result.torrents_kept == []
    assert result.torrents_deleted == []
    for p in made["SNIS-632"]:
        assert p.exists(), f"误删了别的影片: {p}"


def test_collection_guard_can_be_disabled(tmp_path, configure, monkeypatch):
    """关掉保护时恢复旧行为（整包全删），给需要的人留退路。"""
    download = tmp_path / "downloads" / "Collection"
    library = tmp_path / "library"
    (library / "IPX-219").mkdir(parents=True)

    made = _make_collection(download, ["IPX-219", "SNIS-632"])
    source = made["IPX-219"][0]
    link = library / "IPX-219" / "IPX-219.mp4"
    os.link(source, link)

    configure(
        medialink_library_path=str(library),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
        medialink_collection_guard=False,
    )

    all_files = [str(p) for trio in made.values() for p in trio]
    _install_client(monkeypatch, all_files)
    with session_scope() as session:
        session.add(History(hash="D" * 40, code="IPX-219", save_path=str(source)))
    medialink.register_scrape("IPX-219", str(source), str(link))

    medialink.handle_media_deleted(link_path=str(link))

    for trio in made.values():
        for p in trio:
            assert not p.exists(), f"保护已关闭，应整包删除，残留: {p}"


def test_unregistered_torrent_file_with_extra_hardlink_is_kept(
    tmp_path, configure, monkeypatch
):
    """种子内未登记的文件若被别处硬链接引用，不能删 —— 会破坏那边的引用。"""
    download = tmp_path / "downloads" / "task"
    download.mkdir(parents=True)
    library = tmp_path / "library" / "ABS-001"
    library.mkdir(parents=True)
    elsewhere = tmp_path / "another_library"
    elsewhere.mkdir()

    movie = download / "ABS-001.mp4"
    with open(movie, "wb") as fh:
        fh.seek(150 * 1024 * 1024); fh.write(b"M")
    # 种子内的另一个文件，别处也建了硬链接
    shared = download / "bonus.jpg"
    shared.write_bytes(b"img")
    os.link(shared, elsewhere / "bonus.jpg")

    link = library / "ABS-001.mp4"
    os.link(movie, link)
    configure(
        medialink_library_path=str(tmp_path / "library"),
        medialink_delete_enabled=True,
        medialink_webhook_token="",
    )

    _install_client(monkeypatch, [str(movie), str(shared)])
    with session_scope() as session:
        session.add(History(hash="H" * 40, code="ABS-001", save_path=str(movie)))
    medialink.register_scrape("ABS-001", str(movie), str(link))

    result = medialink.handle_media_deleted(link_path=str(link))

    assert not movie.exists(), "登记的影片该删"
    assert shared.exists(), "被别处引用的文件不该删"
    assert (elsewhere / "bonus.jpg").exists()
    assert any("硬链接引用" in e for e in result.errors)


def test_torrent_files_queried_before_deletion(linked, monkeypatch, tmp_path):
    """文件清单必须赶在删种前取 —— 种子删了就查不到了。"""
    source, link = linked
    extra = source.parent / "extra.jpg"
    extra.write_bytes(b"img")

    calls: list[str] = []

    class OrderTrackingClient:
        def list_torrent_files(self, hashes):
            calls.append("list")
            return [str(extra)]

        def delete_torrent(self, hashes, delete_files=False):
            calls.append("delete")
            return list(hashes)

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": OrderTrackingClient())

    with session_scope() as session:
        session.add(History(hash="e" * 40, code="ABS-001", save_path=str(source)))
    medialink.register_scrape("ABS-001", str(source))

    medialink.handle_media_deleted(link_path=str(link))

    assert calls == ["list", "delete"], f"取清单必须在删种之前: {calls}"
    assert not extra.exists()


def test_single_file_torrent_never_deletes_download_root(linked, fake_client):
    """单文件种子直接躺在下载根目录时，绝不能把下载根删掉。"""
    source, link = linked
    download_root = source.parent

    fake_client([str(source)])
    with session_scope() as session:
        session.add(History(hash="f" * 40, code="ABS-001", save_path=str(source)))
    medialink.register_scrape("ABS-001", str(source))

    medialink.handle_media_deleted(link_path=str(link))

    assert not source.exists()
    assert download_root.exists(), "下载根目录不能被删掉"


def test_nested_torrent_dirs_cleaned_but_not_above_task_dir(linked, fake_client):
    """种子内的多层子目录要清干净，但不能越过任务目录往上删。"""
    source, link = linked
    downloads = source.parent
    task = downloads / "ABS-001.1080p"
    subs = task / "subs"
    imgs = task / "images"
    subs.mkdir(parents=True)
    imgs.mkdir()

    movie = task / "ABS-001.mp4"
    movie.write_bytes(b"movie")
    sub = subs / "ABS-001.srt"
    sub.write_bytes(b"sub")
    img = imgs / "cover.jpg"
    img.write_bytes(b"img")

    fake_client([str(movie), str(sub), str(img)])
    with session_scope() as session:
        session.add(History(hash="2" * 40, code="ABS-001", save_path=str(movie)))
    medialink.register_scrape("ABS-001", str(source))

    medialink.handle_media_deleted(link_path=str(link))

    assert not subs.exists() and not imgs.exists()
    assert not task.exists(), "任务目录应被清掉"
    assert downloads.exists(), "下载根目录不能被删掉"


def test_task_dir_kept_when_other_files_remain(linked, fake_client):
    """任务目录里还有种子之外的文件时，目录要保留。"""
    source, link = linked
    task = source.parent / "ABS-001.1080p"
    task.mkdir()
    movie = task / "ABS-001.mp4"
    movie.write_bytes(b"movie")
    extra = task / "我自己放的笔记.txt"
    extra.write_bytes(b"keep me")

    fake_client([str(movie)])
    with session_scope() as session:
        session.add(History(hash="3" * 40, code="ABS-001", save_path=str(movie)))
    medialink.register_scrape("ABS-001", str(source))

    medialink.handle_media_deleted(link_path=str(link))

    assert not movie.exists()
    assert extra.exists(), "种子之外的文件不能删"
    assert task.exists(), "目录非空时必须保留"


def test_torrent_files_absent_falls_back_to_source_path(linked, monkeypatch):
    """下载器查不到清单（种子已被手动删除）时，仍按登记的 source_path 删。"""
    source, link = linked

    class EmptyClient:
        def list_torrent_files(self, hashes):
            return []

        def delete_torrent(self, hashes, delete_files=False):
            return []

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": EmptyClient())

    medialink.register_scrape("ABS-001", str(source))
    result = medialink.handle_media_deleted(link_path=str(link))

    assert not source.exists()
    assert str(source) in result.files_deleted


def test_dry_run_lists_torrent_files(linked, fake_client):
    """演练要把种子里的文件也报出来，且一个都不能删。"""
    source, link = linked
    extra = source.parent / "sample.jpg"
    extra.write_bytes(b"img")

    fake_client([str(source), str(extra)])
    with session_scope() as session:
        session.add(History(hash="0" * 40, code="ABS-001", save_path=str(source)))
    medialink.register_scrape("ABS-001", str(source))

    result = medialink.handle_media_deleted(link_path=str(link), dry_run=True)

    assert str(extra) in result.files_deleted
    assert extra.exists() and source.exists()


def test_client_without_list_method_is_skipped(linked, monkeypatch):
    """老下载器没实现 list_torrent_files 时要跳过，不能抛异常。"""
    source, link = linked

    class LegacyClient:
        def delete_torrent(self, hashes, delete_files=False):
            return list(hashes)

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, "list_configured_clients", lambda: ["qbittorrent"])
    monkeypatch.setattr(dc, "get_download_client", lambda name="": LegacyClient())

    with session_scope() as session:
        session.add(History(hash="1" * 40, code="ABS-001", save_path=str(source)))
    medialink.register_scrape("ABS-001", str(source))

    result = medialink.handle_media_deleted(link_path=str(link))

    assert not source.exists()
    assert not result.errors


# ----------------------------------------------------------------------
def test_scrape_webhook_repairs_unescaped_backslashes(linked, configure):
    """MDCng 模板输出的 Windows 路径常带未转义反斜杠，JSON 非法但要能救回来。"""
    from fastapi.testclient import TestClient
    from app.api import create_app

    source, link = linked
    configure(medialink_webhook_token="s3cret")

    body = (
        '{"event":"finished","number":"ABS-001","source_path":"'
        + str(source)
        + '"}'
    )
    client = TestClient(create_app())
    response = client.post(
        "/api/v1/webhook/scrape",
        content=body.encode(),
        headers={"Content-Type": "application/json", "X-Cinefold-Token": "s3cret"},
    )

    payload = response.json()
    assert payload["code"] == 200, payload
    assert str(link) in payload["data"]["links"]


@pytest.mark.parametrize(
    "raw, expected",
    [
        # 目录名以 t/b/n/r/f 开头时，\t \b \n 等不能被当成控制字符转义
        (r'{"p":"D:\test\backup\new\report\file.mp4"}',
         "D:\\test\\backup\\new\\report\\file.mp4"),
        (r'{"p":"E:\media\JAV\ABS-001.mp4"}', "E:\\media\\JAV\\ABS-001.mp4"),
        # 已正确转义的输入不应被二次破坏
        ('{"p":"D:\\\\ok\\\\path.mp4"}', "D:\\ok\\path.mp4"),
        # 正常的 POSIX 路径
        ('{"p":"/mnt/media/ABS-001.mp4"}', "/mnt/media/ABS-001.mp4"),
    ],
)
def test_parse_body_repairs_windows_paths(raw, expected):
    """未转义反斜杠的修复不能把路径里的 \\t \\b 误当控制字符。"""
    import asyncio

    from app.api.endpoints.webhook import _parse_body

    class FakeRequest:
        async def body(self):
            return raw.encode()

    parsed = asyncio.get_event_loop().run_until_complete(_parse_body(FakeRequest()))
    assert parsed.get("p") == expected


@pytest.mark.parametrize("via", ["header", "query"])
def test_webhook_accepts_token_via_header_or_query(linked, configure, via):
    """密钥可以走请求头，也可以走 query —— 有些工具不支持自定义头。"""
    from fastapi.testclient import TestClient
    from app.api import create_app

    source, link = linked
    configure(medialink_webhook_token="s3cret")
    medialink.register_scrape("ABS-001", str(source))

    client = TestClient(create_app())
    url = "/api/v1/webhook/emby?dry_run=1"
    headers = {}
    if via == "header":
        headers["X-Cinefold-Token"] = "s3cret"
    else:
        url += "&token=s3cret"

    response = client.post(
        url,
        json={"Event": "item.remove", "Item": {"Path": str(link)}},
        headers=headers,
    )

    assert response.json()["code"] == 200, response.json()


def test_webhook_rejects_bad_token(configure):
    from fastapi.testclient import TestClient
    from app.api import create_app

    configure(medialink_webhook_token="s3cret")

    client = TestClient(create_app())
    response = client.post(
        "/api/v1/webhook/emby",
        json={"Event": "item.remove", "Item": {"Path": "/x/y.mp4"}},
        headers={"X-Cinefold-Token": "wrong"},
    )

    assert response.json()["code"] == 403


def test_emby_webhook_ignores_non_delete_events(linked):
    from fastapi.testclient import TestClient
    from app.api import create_app

    source, link = linked
    medialink.register_scrape("ABS-001", str(source))

    client = TestClient(create_app())
    response = client.post(
        "/api/v1/webhook/emby",
        json={"Event": "library.new", "Item": {"Path": str(link)}},
    )

    assert response.json()["data"]["ignored"] is True
    assert source.exists()


def test_emby_webhook_deletes_on_item_remove(linked):
    from fastapi.testclient import TestClient
    from app.api import create_app

    source, link = linked
    medialink.register_scrape("ABS-001", str(source))
    link.unlink()  # 真实删除回调到达前，播放文件应已由媒体服务器删除。

    client = TestClient(create_app())
    response = client.post(
        "/api/v1/webhook/emby",
        json={"Event": "item.remove", "Item": {"Path": str(link)}},
    )

    assert response.json()["code"] == 200
    assert not source.exists()
    assert not link.exists()


@pytest.mark.parametrize('dry_run', [False, True])
def test_emby_webhook_ignores_registered_dir_event_with_code(linked, dry_run):
    """演员目录条目重建不能展开到其中的影片，即使带有番号。"""
    from fastapi.testclient import TestClient
    from app.api import create_app

    source, link = linked
    medialink.register_scrape("ABS-001", str(source))

    client = TestClient(create_app())
    response = client.post(
        f"/api/v1/webhook/emby?dry_run={int(dry_run)}",
        json={
            "Event": "library.deleted",
            "Item": {"Path": str(Path(link).parent), "Name": "ABS-001 某演员"},
        },
    )

    body = response.json()
    assert body["code"] == 200, body
    assert body['data']['ignored'] is True
    assert source.exists() and link.exists()
    with session_scope() as session:
        assert session.get(MediaLink, str(link)) is not None


def test_emby_webhook_ignores_empty_dir_event(linked):
    """影片删完后空掉的演员目录，Emby 会补一条回调，这类要静默忽略。"""
    from fastapi.testclient import TestClient
    from app.api import create_app

    source, link = linked
    medialink.register_scrape("ABS-001", str(source))

    client = TestClient(create_app())
    response = client.post(
        "/api/v1/webhook/emby",
        json={
            "Event": "library.deleted",
            "Item": {"Path": "/mnt/media/某个空目录", "Name": "某演员"},
        },
    )

    assert response.json()["data"]["ignored"] is True
    assert source.exists() and link.exists()


# ----------------------------------------------------------------------
# 硬链接保护
# ----------------------------------------------------------------------
@pytest.fixture
def callback_media(linked, monkeypatch):
    """真实文件/数据库配合隔离的双下载器，检查误回调绝不产生删除副作用。"""
    source, link = linked
    sidecar = link.with_suffix('.nfo')
    sidecar.write_text('<movie/>', encoding='utf-8')
    torrent_hash = 'e' * 40
    with session_scope() as session:
        session.add(MediaLink(code='ABS-001', source_path=str(source), link_path=str(link)))
        session.add(History(hash=torrent_hash, code='ABS-001', save_path=str(source)))
    deleted = []

    class Client:
        def delete_torrent(self, hashes, delete_files=False):
            deleted.append((list(hashes), delete_files))
            return list(hashes)

    import app.modules.downloadclient as dc
    monkeypatch.setattr(dc, 'list_configured_clients', lambda: ['qbittorrent', 'transmission'])
    monkeypatch.setattr(dc, 'get_download_client', lambda *a, **k: Client())
    monkeypatch.setattr(medialink, '_torrent_hashes_by_path', lambda paths: [])
    monkeypatch.setattr(medialink, '_plan_torrent_deletion', lambda hashes, paths: (hashes, [], {}))
    return source, link, sidecar, torrent_hash, deleted


@pytest.mark.parametrize('condition', ['exists', 'wrong_directory', 'missing_directory', 'permission', 'restored'])
def test_emby_callback_preserves_media_on_unconfirmed_delete(callback_media, monkeypatch, condition):
    source, link, sidecar, torrent_hash, deleted = callback_media
    requested = str(link)
    if condition == 'wrong_directory':
        requested = str(link.parent.parent / 'other-actor' / link.name)
    elif condition == 'missing_directory':
        link.parent.rename(link.parent.with_name('offline'))
    elif condition == 'permission':
        real_lstat = Path.lstat

        def lstat(path, *args, **kwargs):
            if path == link:
                raise PermissionError('unavailable')
            return real_lstat(path, *args, **kwargs)

        monkeypatch.setattr(Path, 'lstat', lstat)
    elif condition == 'restored':
        link.unlink()

        def plan(hashes, paths):
            os.link(source, link)  # 下载器查询期间，视频由重试或外部工具恢复。
            return hashes, [], {}

        monkeypatch.setattr(medialink, '_plan_torrent_deletion', plan)

    result = medialink.handle_emby_deleted(requested)
    assert result['ignored'] is True
    assert source.read_bytes() == b'x' * 1024
    assert deleted == []
    stored_sidecar = (sidecar.parent.with_name('offline') / sidecar.name
                      if condition == 'missing_directory' else sidecar)
    assert stored_sidecar.read_text(encoding='utf-8') == '<movie/>'
    with session_scope() as session:
        assert session.get(MediaLink, str(link)) is not None
        assert session.get(History, torrent_hash) is not None


@pytest.mark.parametrize('payload_kind', ['file', 'directory', 'code_only'])
def test_emby_refresh_callback_does_not_delete_existing_media(callback_media, payload_kind):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.endpoints.webhook import router

    source, link, sidecar, torrent_hash, deleted = callback_media
    app = FastAPI()
    app.include_router(router)
    item = {'Name': 'ABS-001'}
    if payload_kind != 'code_only':
        item['Path'] = str(link if payload_kind == 'file' else link.parent)
    response = TestClient(app).post('/webhook/emby', json={'Event': 'library.deleted', 'Item': item})
    assert response.json()['data']['ignored'] is True
    assert source.exists() and link.exists() and sidecar.exists()
    assert deleted == []


def test_emby_deleted_file_cleans_source_once(callback_media):
    source, link, sidecar, torrent_hash, deleted = callback_media
    link.unlink()
    result = medialink.handle_emby_deleted(str(link))
    assert not result.get('ignored') and not result['errors']
    assert not source.exists() and not sidecar.exists()
    assert deleted == [([torrent_hash], False), ([torrent_hash], False)]
    with session_scope() as session:
        assert session.get(MediaLink, str(link)) is None
        assert session.get(History, torrent_hash) is None
    assert medialink.handle_emby_deleted(str(link))['ignored'] is True
    assert len(deleted) == 2


def test_emby_deleted_file_dry_run_keeps_source_and_torrents(callback_media):
    source, link, sidecar, torrent_hash, deleted = callback_media
    link.unlink()
    result = medialink.handle_emby_deleted(str(link), dry_run=True)
    assert result['dry_run'] and str(source) in result['files_deleted']
    assert source.exists() and sidecar.exists() and deleted == []
    with session_scope() as session:
        assert session.get(MediaLink, str(link)) is not None
        assert session.get(History, torrent_hash) is not None


def test_emby_deleted_file_respects_rebuild_protection(callback_media, monkeypatch):
    from app.services import scrapemaintenance
    source, link, sidecar, torrent_hash, deleted = callback_media
    link.unlink()
    monkeypatch.setattr(scrapemaintenance, 'protects_delete', lambda path: True)
    result = medialink.handle_emby_deleted(str(link))
    assert result['ignored'] and '删除保护' in result['reason']
    assert source.exists() and sidecar.exists() and deleted == []


@pytest.fixture
def emby_stack(tmp_path, configure, monkeypatch):
    from app.modules import downloadclient

    library = tmp_path / 'library'
    directory = library / 'movies'
    downloads = tmp_path / 'downloads' / 'release'
    directory.mkdir(parents=True)
    downloads.mkdir(parents=True)
    configure(medialink_library_path=str(library), medialink_delete_enabled=True)

    def register(source, link):
        source.write_bytes(b'video')
        os.link(source, link)
        identity = source.stat()
        with session_scope() as session:
            session.add(MediaLink(link_path=str(link), source_path=str(source), code='ABS-001',
                                  device=identity.st_dev, inode=identity.st_ino, size=identity.st_size))

    first, second = (directory / f'ABS-001-CD{i}.mp4' for i in (1, 2))
    first_source, second_source = (downloads / f'ABS-001_{i}.mp4' for i in (1, 2))
    register(first_source, first)
    register(second_source, second)
    poster = downloads / 'poster.jpg'
    poster.write_bytes(b'image')
    hashes = {'a' * 40: [str(path) for path in (first_source, second_source, poster)]}
    with session_scope() as session:
        session.add(History(hash='a' * 40, code='ABS-001', save_path=str(downloads)))
    deleted, unwanted = [], []

    class Client:
        def list_torrent_files(self, requested):
            return hashes.get(requested[0], [])

        def delete_torrent(self, requested, delete_files=False):
            assert not delete_files
            deleted.extend(requested)
            return requested

        def unwant_torrent_files(self, torrent_hash, paths):
            unwanted.append((torrent_hash, paths))
            return len(paths), 1

    monkeypatch.setattr(downloadclient, 'list_configured_clients', lambda: ['qbittorrent'])
    monkeypatch.setattr(downloadclient, 'get_download_client', lambda *args: Client())
    monkeypatch.setattr(medialink, '_torrent_hashes_by_path', lambda paths: [])
    return SimpleNamespace(first=first, second=second, first_source=first_source, second_source=second_source,
                           poster=poster, hashes=hashes, deleted=deleted, unwanted=unwanted, register=register)


@pytest.mark.parametrize('second_present', [False, True])
def test_emby_stacked_movie_deletes_both_registered_parts(emby_stack, monkeypatch, second_present):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from app.api.endpoints.webhook import router
    from app.modules.notify import deletion
    from app.database.models import DeletionRecord

    case = emby_stack
    version = case.first.with_name('ABS-001-U-CD2.mp4')
    version_source = case.first_source.with_name('other-version.mp4')
    case.register(version_source, version)
    case.hashes['b' * 40] = [str(version_source)]
    with session_scope() as session:
        session.add(History(hash='b' * 40, code='ABS-001', save_path=str(version_source)))
    nfo = case.second.with_suffix('.nfo')
    nfo.write_text('<movie/>', encoding='utf-8')
    case.first.unlink()
    if not second_present:
        case.second.unlink()

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    notices = []
    notifier = SimpleNamespace(send_text_message=lambda text: notices.append(text) or True)
    monkeypatch.setattr(deletion, 'get_notifiers', lambda: [notifier])
    payload = {'Event': 'library.deleted', 'Item': {'Path': str(case.first)}}
    link_paths = [str(case.first), str(case.second)]

    preview = client.post('/webhook/emby?dry_run=true', json=payload).json()['data']
    assert preview['dry_run'] and preview['links_deleted'] == link_paths
    assert case.second.exists() == second_present
    assert case.second_source.exists() and not case.deleted and not notices

    result = client.post('/webhook/emby', json=payload).json()['data']
    assert result['links_deleted'] == link_paths and not result['errors']
    assert case.deleted == ['a' * 40] and not case.unwanted
    assert not any(path.exists() for path in (case.first_source, case.second_source, case.second, case.poster, nfo))
    assert version.exists() and version_source.exists()
    with session_scope() as session:
        assert all(session.get(MediaLink, path) is None for path in link_paths)
        assert session.get(History, 'b' * 40) is not None
        audit = session.scalar(select(DeletionRecord).where(DeletionRecord.link_path == str(case.first)))
        assert audit.status == 'completed' and audit.result['links_deleted'] == link_paths
    assert len(notices) == 1 and 'Emby 联动删除完成' in notices[0]
    assert case.first.name in notices[0] and case.second.name in notices[0]
    assert client.post('/webhook/emby', json=payload).json()['data']['ignored']
    assert len(notices) == 1


@pytest.mark.parametrize('reason', ['first_present', 'unproven_torrent', 'changed_link', 'other_hardlink'])
def test_emby_stack_requires_complete_identity_before_cleanup(emby_stack, reason):
    case = emby_stack
    requested = case.second if reason == 'first_present' else case.first
    requested.unlink()
    if reason == 'unproven_torrent':
        case.hashes['a' * 40].remove(str(case.second_source))
    if reason == 'changed_link':
        case.second.unlink()
        case.second.write_bytes(b'other')
    if reason == 'other_hardlink':
        os.link(case.second_source, case.second_source.with_name('other-link.mp4'))

    result = medialink.handle_emby_deleted(str(requested))
    assert result['ignored'] and result['blocked']
    assert case.first_source.exists() and case.second_source.exists() and case.poster.exists()
    assert not case.deleted and not case.unwanted


def test_emby_stack_preserves_other_video_in_same_seed(emby_stack):
    case = emby_stack
    other = case.poster.with_name('another-movie.mp4')
    other.write_bytes(b'another movie')
    case.hashes['a' * 40].append(str(other))
    case.first.unlink()

    result = medialink.handle_emby_deleted(str(case.first))
    assert not result['errors'] and not case.deleted
    assert case.unwanted == [('a' * 40, [str(case.first_source), str(case.second_source)])]
    assert not any(path.exists() for path in (case.first_source, case.second_source, case.second))
    assert other.exists() and case.poster.exists()


def test_emby_stack_keeps_files_when_downloader_cannot_remove_seed(emby_stack, monkeypatch):
    from app.modules import downloadclient

    case = emby_stack
    client = downloadclient.get_download_client('qbittorrent')
    monkeypatch.setattr(client, 'delete_torrent', lambda *args, **kwargs: [])
    monkeypatch.setattr(downloadclient, 'get_download_client', lambda *args: client)
    case.first.unlink()

    result = medialink.handle_emby_deleted(str(case.first))
    assert result['errors'] and not result['files_deleted'] and not case.deleted
    assert all(path.exists() for path in (case.first_source, case.second_source, case.second, case.poster))


def test_delete_refuses_source_with_external_hardlink(linked, tmp_path):
    """源文件还被别处硬链接引用时不删它。

    删了那些引用会全部变成坏文件，而空间根本不会释放 —— 引用计数没到 0。
    """
    source, link = linked
    external = tmp_path / "another_library"
    external.mkdir()
    extra = external / "ABS-001.mp4"
    os.link(source, extra)

    medialink.register_scrape("ABS-001", str(source))
    result = medialink.handle_media_deleted(link_path=str(link), dry_run=False)

    # 源文件与外部引用都得留着
    assert source.exists()
    assert extra.exists()
    assert extra.read_bytes() == source.read_bytes()
    # 媒体库那份链接仍然删掉 —— 那是本次删除的目标
    assert not link.exists()
    assert any("其它硬链接引用" in e for e in result.errors)
    assert str(source) not in result.files_deleted


def test_scrape_dir_survives_empty_dir_pruning(tmp_path, configure):
    """刮削输出目录清空后不能被删 —— 删了 Emby 会认为整个媒体库掉线。

    库根设成分类目录的上一层时才会触发：ABS-001/ 空了往上删到日本AV/，
    日本AV/ 也空了就会被一起删掉。
    """
    library = tmp_path / "h_video"
    scrape = library / "日本AV"
    movie = scrape / "ABS-001"
    source_dir = tmp_path / "downloads"
    movie.mkdir(parents=True)
    source_dir.mkdir()

    source = source_dir / "abs-001.mp4"
    source.write_bytes(b"x" * 512)
    link = movie / "ABS-001.mp4"
    os.link(source, link)

    configure(
        medialink_library_path=str(library),
        medialink_scrape_dir=str(scrape),
        medialink_delete_enabled=True,
    )
    medialink.register_scrape("ABS-001", str(source))

    medialink.handle_media_deleted(link_path=str(link), dry_run=False)

    # 番号目录空了应该被清掉，但刮削输出目录必须留着
    assert not movie.exists()
    assert scrape.is_dir()
    assert library.is_dir()


def test_delete_proceeds_once_external_hardlink_is_gone(linked, tmp_path):
    source, link = linked
    external = tmp_path / "another_library"
    external.mkdir()
    extra = external / "ABS-001.mp4"
    os.link(source, extra)
    extra.unlink()

    medialink.register_scrape("ABS-001", str(source))
    result = medialink.handle_media_deleted(link_path=str(link), dry_run=False)

    assert not source.exists()
    assert not any("其它硬链接引用" in e for e in result.errors)


# ---------------------------------------------------------------- 扣留信息
@pytest.fixture
def clean_holds():
    """扣留表不在 clean_tables 范围内，用到的用例自己清。"""
    from app.database.models import PendingDelete

    def _clear():
        with session_scope() as session:
            for row in session.query(PendingDelete).all():
                session.delete(row)
    _clear()
    yield
    _clear()


def test_attach_holds_reports_delete_deadline(clean_holds):
    """扣留中的链接要带上预计删除时刻，页面才能显示「什么时候删」。"""
    from datetime import datetime, timedelta

    from app.api.endpoints.medialink import _attach_holds
    from app.database.models import PendingDelete

    detected = datetime.now() - timedelta(seconds=600)
    with session_scope() as session:
        session.add(PendingDelete(
            link_path="/library/ABS-001.mp4",
            watch_id=1,
            code="ABS-001",
            source_path="/downloads/abs-001.mp4",
            side="source",
            detected_time=detected,
        ))

    items = [
        {"link_path": "/library/ABS-001.mp4"},
        {"link_path": "/library/ABS-002.mp4"},
    ]
    _attach_holds(items, grace=1800)

    hold = items[0]["pending_delete"]
    assert hold["side"] == "source"
    assert hold["delete_at"] == (detected + timedelta(seconds=1800)).isoformat()
    # 已等 600s，宽限期 1800s，还剩约 1200s
    assert 1100 < hold["seconds_left"] <= 1200
    # 没有扣留的记录显式给 None，前端据此判断不显示
    assert items[1]["pending_delete"] is None


def test_attach_holds_zero_left_when_grace_passed(clean_holds):
    """宽限期已过的显示为 0，前端据此提示「下轮对账将删除」。"""
    from datetime import datetime, timedelta

    from app.api.endpoints.medialink import _attach_holds
    from app.database.models import PendingDelete

    with session_scope() as session:
        session.add(PendingDelete(
            link_path="/library/ABS-003.mp4",
            watch_id=1,
            code="ABS-003",
            side="library",
            detected_time=datetime.now() - timedelta(seconds=3600),
        ))

    items = [{"link_path": "/library/ABS-003.mp4"}]
    _attach_holds(items, grace=1800)

    assert items[0]["pending_delete"]["seconds_left"] == 0


def test_total_size_dedupes_hardlinks(tmp_path):
    """占用总量按 inode 去重：多条链接指向同一份数据只算一次。

    硬链接与源文件共享 inode，两侧各 stat 一次再相加会把每部片子算成
    两倍；同一部片子在多个分类目录里各放一条链接则会翻更多倍。
    这个页面的数是给人判断"占了多少盘"用的，翻倍就没有意义了。
    """
    from app.api.endpoints import medialink as api

    source = tmp_path / "src.mp4"
    source.write_bytes(b"x" * 3000)
    library = tmp_path / "lib"
    library.mkdir()
    # 同一份数据两条硬链接
    first = library / "one.mp4"
    second = library / "two.mp4"
    os.link(source, first)
    os.link(source, second)
    # 另一部独立的片子
    other_src = tmp_path / "other.mp4"
    other_src.write_bytes(b"y" * 500)
    other_link = library / "other.mp4"
    os.link(other_src, other_link)

    st, st_other = first.stat(), other_link.stat()
    paths = [str(first), str(second), str(other_link)]
    with session_scope() as session:
        for path, src, stat in (
            (str(first), str(source), st),
            (str(second), str(source), st),
            (str(other_link), str(other_src), st_other),
        ):
            session.merge(MediaLink(
                link_path=path,
                code="SIZE-" + Path(path).stem,
                source_path=src,
                inode=stat.st_ino or None,
                device=stat.st_dev or None,
            ))

    try:
        api._drop_stats_cache()
        api._exists_cache.clear()
        # 大小落库后才能聚合，先跑一轮回填
        medialink.refresh_sizes(force=True)
        result = api._total_size()
        # 3500 而不是 6500（重复计一条链接）或 7000（两侧都算）
        assert result["bytes"] == 3500
        assert result["files"] == 2
    finally:
        api._drop_stats_cache()
        with session_scope() as session:
            for path in paths:
                row = session.get(MediaLink, path)
                if row is not None:
                    session.delete(row)


def test_sort_and_filter_by_size(tmp_path):
    """按大小排序与筛选。都下推成 SQL，不再全表扫盘。"""
    from app.api import create_app
    from app.api.endpoints import get_current_user
    from app.api.endpoints import medialink as api
    from fastapi.testclient import TestClient

    library = tmp_path / "lib"
    library.mkdir()
    # 三部片子，体积递增
    made = []
    for name, kb in (("SORT-A", 1), ("SORT-B", 100), ("SORT-C", 3000)):
        video = library / f"{name}.mp4"
        video.write_bytes(b"x" * (kb * 1024))
        made.append(str(video))
        with session_scope() as session:
            session.merge(MediaLink(
                link_path=str(video), code=name, source_path=str(video),
                inode=None, device=None,
            ))

    api._drop_stats_cache()
    api._exists_cache.clear()
    medialink.refresh_sizes(force=True)

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: "tester"
    client = TestClient(app)

    def codes(**params):
        payload = client.get("/api/v1/medialinks", params={
            "keyword": "SORT-", **params,
        }).json()
        assert payload["code"] == 200, payload
        return [i["code"] for i in payload["data"]["items"]]

    try:
        assert codes(sort="size_desc") == ["SORT-C", "SORT-B", "SORT-A"]
        assert codes(sort="size_asc") == ["SORT-A", "SORT-B", "SORT-C"]
        # 番号排序两个方向
        assert codes(sort="code_asc") == ["SORT-A", "SORT-B", "SORT-C"]
        assert codes(sort="code_desc") == ["SORT-C", "SORT-B", "SORT-A"]
        # 体积下限：只剩最大的那部（3000KB ≈ 0.00286 GB）
        assert codes(min_gb=0.002) == ["SORT-C"]
        # 上限：把最大的排除掉
        assert set(codes(max_gb=0.002)) == {"SORT-A", "SORT-B"}
    finally:
        api._drop_stats_cache()
        with session_scope() as session:
            for path in made:
                row = session.get(MediaLink, path)
                if row is not None:
                    session.delete(row)


def test_size_filter_backfills_before_filtering(tmp_path):
    """带体积筛选的首次请求就该筛出结果，不必先无筛选访问一次。

    筛选是 SQL 条件，而存量记录的 size 是 NULL —— NULL >= 10GB 永远
    不成立。如果不在筛选前回填，结果是空的；而「就地补探当前页」只作用
    于已返回的行，空结果永远填不上自己，这个筛选就永久失效。
    """
    from app.api import create_app
    from app.api.endpoints import get_current_user
    from app.api.endpoints import medialink as api
    from fastapi.testclient import TestClient

    library = tmp_path / "lib"
    library.mkdir()
    made = []
    for name, mb in (("PROBE-BIG", 12), ("PROBE-SMALL", 1)):
        video = library / f"{name}.mp4"
        video.write_bytes(b"x" * (mb * 1024 * 1024))
        made.append(str(video))
        with session_scope() as session:
            # 存量记录：size / size_probe_time 都是空的
            session.merge(MediaLink(
                link_path=str(video), code=name, source_path=str(video),
            ))

    api._drop_stats_cache()
    api._exists_cache.clear()

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: "tester"
    client = TestClient(app)

    try:
        # 关键：第一次请求就带筛选，中间不做任何无筛选访问
        payload = client.get("/api/v1/medialinks", params={
            "keyword": "PROBE-", "min_gb": 0.005,
        }).json()
        assert payload["code"] == 200, payload
        items = payload["data"]["items"]
        assert [i["code"] for i in items] == ["PROBE-BIG"], payload["data"]
        # 回填顺带把大小写进了库
        assert items[0]["size"] == 12 * 1024 * 1024
    finally:
        api._drop_stats_cache()
        with session_scope() as session:
            for path in made:
                row = session.get(MediaLink, path)
                if row is not None:
                    session.delete(row)


def test_refresh_sizes_fills_everything_by_default(tmp_path):
    """默认不限量，一轮把剩下的全填完。

    此前默认 limit=500，定时任务每半小时一轮 —— 上万条要磨十几个小时，
    这期间体积排序和筛选都是残缺的。大小就在文件元数据里（一次 stat），
    并发探完上万条只要几秒，没有理由分批。
    """
    library = tmp_path / "lib"
    library.mkdir()
    made = []
    for i in range(600):
        video = library / f"MANY-{i:04d}.mp4"
        video.write_bytes(b"x" * 128)
        made.append(str(video))

    with session_scope() as session:
        for i, path in enumerate(made):
            session.add(MediaLink(
                link_path=path, code=f"MANY-{i:04d}", source_path=path,
            ))

    try:
        # 一轮就该全填完，而不是停在 500
        result = medialink.refresh_sizes(with_subtitle=False)
        assert result["probed"] == 600, result
        assert result["remaining"] == 0, result
    finally:
        with session_scope() as session:
            for path in made:
                row = session.get(MediaLink, path)
                if row is not None:
                    session.delete(row)


def test_refresh_sizes_can_skip_subtitles(tmp_path):
    """with_subtitle=False 只填大小，不碰字幕。

    两者代价差一个数量级：大小是元数据里现成的，字幕要列目录、
    没外挂时还要读文件头找内挂轨。上万条时字幕占掉几乎全部时间。
    """
    video = tmp_path / "SKIP-1.mp4"
    video.write_bytes(b"x" * 256)
    with session_scope() as session:
        session.merge(MediaLink(
            link_path=str(video), code="SKIP-1", source_path=str(video),
        ))

    try:
        medialink.refresh_sizes(with_subtitle=False)
        with session_scope() as session:
            row = session.get(MediaLink, str(video))
            assert row.size == 256
            # 字幕没探，仍是空 —— 留给 refresh_subtitles
            assert row.has_subtitle is None

        medialink.refresh_subtitles()
        with session_scope() as session:
            row = session.get(MediaLink, str(video))
            assert row.has_subtitle is False
    finally:
        with session_scope() as session:
            row = session.get(MediaLink, str(video))
            if row is not None:
                session.delete(row)


def _register_callback_identity(link, source):
    info = source.stat()
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        row.inode, row.device = info.st_ino, info.st_dev


def test_stable_filesystem_identity_accepts_device_number_drift(callback_media, monkeypatch):
    source, link, sidecar, torrent_hash, deleted = callback_media
    _register_callback_identity(link, source)
    monkeypatch.setattr(medialink, 'filesystem_id', lambda path: 'persistent-fs')
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        row.device += 100
        row.filesystem_id = 'persistent-fs'
    _remove_callback_directory(link, sidecar)
    result = medialink.handle_emby_deleted(str(link))
    assert not result.get('ignored') and not result['errors']
    assert not source.exists() and len(deleted) == 2


@pytest.mark.parametrize(('condition', 'reason'), [
    ('unknown_fs', '旧关联缺少 filesystem_id'),
    ('changed_fs', '当前 filesystem_id 与登记值不同'),
    ('unreadable_fs', '无法读取媒体库根目录的 filesystem_id'),
    ('changed_inode', '源文件身份已变化'),
    ('changed_size', '源文件身份已变化'),
])
def test_device_drift_does_not_bypass_file_identity(callback_media, monkeypatch, condition, reason):
    source, link, sidecar, torrent_hash, deleted = callback_media
    _register_callback_identity(link, source)
    monkeypatch.setattr(medialink, 'filesystem_id', lambda path: None if condition == 'unreadable_fs' else 'current-fs')
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        row.device += 100
        row.filesystem_id = {'unknown_fs': None, 'changed_fs': 'old-fs'}.get(condition, 'current-fs')
        row.size = source.stat().st_size + (1 if condition == 'changed_size' else 0)
        if condition == 'changed_inode':
            row.inode += 1
    _remove_callback_directory(link, sidecar)
    result = medialink.handle_emby_deleted(str(link))
    assert result['ignored'] and reason in result['reason']
    assert source.exists() and not deleted


def test_storage_backfill_verifies_pair_before_updating_and_allows_future_delete(callback_media, monkeypatch):
    from app.scheduler import refresh_link_sizes

    source, link, sidecar, torrent_hash, deleted = callback_media
    _register_callback_identity(link, source)
    monkeypatch.setattr(medialink, 'filesystem_id', lambda path: 'persistent-fs')
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        row.device += 100
        row.size = source.stat().st_size
    refresh_link_sizes()
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        assert row.filesystem_id == 'persistent-fs' and row.device == source.stat().st_dev
    assert source.exists() and link.exists() and sidecar.exists() and not deleted
    assert medialink.refresh_storage_identities()['checked'] == 0
    _remove_callback_directory(link, sidecar)
    assert not medialink.handle_emby_deleted(str(link)).get('ignored')
    assert not source.exists()


@pytest.mark.parametrize('condition', ['missing_link', 'replaced_source', 'wrong_inode', 'unknown_size', 'changed_fs', 'symlink'])
def test_storage_backfill_refuses_unproven_pairs(callback_media, monkeypatch, condition):
    source, link, sidecar, torrent_hash, deleted = callback_media
    _register_callback_identity(link, source)
    monkeypatch.setattr(medialink, 'filesystem_id', lambda path: 'persistent-fs')
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        row.device += 100
        old_device = row.device
        row.size = None if condition == 'unknown_size' else source.stat().st_size
        if condition == 'wrong_inode':row.inode += 1
        if condition == 'changed_fs':row.filesystem_id = 'other-fs'
    if condition == 'missing_link':link.unlink()
    if condition == 'replaced_source':
        source.rename(source.with_suffix('.original'))
        source.write_bytes(b'replacement')
    if condition == 'symlink':
        link.unlink()
        try:link.symlink_to(source)
        except OSError:pytest.skip('symlinks unavailable')
    assert medialink.refresh_storage_identities()['updated'] == 0
    with session_scope() as session:
        assert session.get(MediaLink, str(link)).device == old_device
    assert source.exists() and not deleted


def test_storage_backfill_does_not_overwrite_concurrent_registration(callback_media, monkeypatch):
    source, link, sidecar, torrent_hash, deleted = callback_media
    _register_callback_identity(link, source)
    original_inode = source.stat().st_ino
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        row.device += 100
        row.size = source.stat().st_size
    calls = []
    def identity(path):
        calls.append(str(path))
        if len(calls) == 2:
            with session_scope() as session:
                row = session.get(MediaLink, str(link))
                row.inode = original_inode + 1
                row.filesystem_id = 'new-registration'
        return 'persistent-fs'
    monkeypatch.setattr(medialink, 'filesystem_id', identity)
    assert medialink.refresh_storage_identities()['updated'] == 0
    with session_scope() as session:
        row = session.get(MediaLink, str(link))
        assert row.inode == original_inode + 1 and row.filesystem_id == 'new-registration'


def _remove_callback_directory(link, sidecar):
    link.unlink()
    sidecar.unlink()
    link.parent.rmdir()


def test_emby_removed_last_video_directory_cleans_only_registered_source(callback_media):
    source, link, sidecar, torrent_hash, deleted = callback_media
    _register_callback_identity(link, source)
    _remove_callback_directory(link, sidecar)
    result = medialink.handle_emby_deleted(str(link))
    assert not result.get('ignored') and not result['errors']
    assert not source.exists() and len(deleted) == 2
    assert medialink.handle_emby_deleted(str(link))['ignored'] is True


@pytest.mark.parametrize('condition', ['identity_missing', 'source_replaced', 'root_missing', 'other_hardlink', 'renamed_directory', 'permission'])
def test_emby_missing_parent_keeps_source_when_storage_cannot_be_confirmed(callback_media, monkeypatch, condition):
    source, link, sidecar, torrent_hash, deleted = callback_media
    _register_callback_identity(link, source)
    if condition == 'renamed_directory':
        link.parent.rename(link.parent.with_name('moved'))
    else:
        _remove_callback_directory(link, sidecar)
    if condition == 'identity_missing':
        with session_scope() as session:
            session.get(MediaLink, str(link)).inode = None
    elif condition == 'source_replaced':
        source.rename(source.with_suffix('.original'))
        source.write_bytes(b'replacement')
    elif condition == 'root_missing':
        link.parent.parent.rename(link.parent.parent.with_name('unmounted'))
    elif condition == 'other_hardlink':
        os.link(source, source.with_suffix('.retained'))
    elif condition == 'permission':
        real_scandir = medialink.os.scandir
        def scandir(path):
            if Path(path) == link.parent.parent:
                raise PermissionError('unavailable')
            return real_scandir(path)
        monkeypatch.setattr(medialink.os, 'scandir', scandir)
    result = medialink.handle_emby_deleted(str(link))
    assert result['ignored'] is True and source.exists() and deleted == []
    with session_scope() as session:
        assert session.get(MediaLink, str(link)) is not None
        assert session.get(History, torrent_hash) is not None


@pytest.fixture
def trash_media(linked):
    from datetime import datetime
    from app.database.models import ScrapeSourceVideo
    from app.database.models.medialink import MediaTrash
    from app.services.scrapeinventory import key
    source, link = linked
    medialink.register_scrape('ABS-001', str(source), str(link))
    with session_scope() as session:
        session.add(ScrapeSourceVideo(source_key=key(source), name=source.name, path=str(source),
                                     links=[str(link)], artifact_status='complete', indexed_at=datetime.now()))
    yield source, link
    with session_scope() as session:
        session.query(MediaTrash).filter_by(source_key=key(source)).delete()
        session.query(ScrapeSourceVideo).filter_by(source_key=key(source)).delete()


def test_trash_preview_restore_and_conflict(trash_media):
    from app.services import mediatrash as trash
    from app.database.models import ScrapeSourceVideo
    from app.services.scrapeinventory import key
    source, link = trash_media
    nfo = link.with_suffix('.nfo')
    nfo.write_text('original')
    other = link.with_name('other.mkv')
    other.write_bytes(b'other')
    poster = link.with_name('poster.jpg')
    poster.write_bytes(b'poster')
    assert trash.move(str(link))['sidecars'] == [str(nfo)]
    assert link.is_file() and not trash.blocks_auto_import(source)
    item = trash.move(str(link), False)
    assert poster.exists() and other.exists() and not nfo.exists() and not link.exists()
    assert trash.blocks_auto_import(source) and Path(item['trash_path']).samefile(source)
    with session_scope() as session:
        assert session.get(ScrapeSourceVideo, key(source)).artifact_status == 'trashed'
    assert medialink.handle_emby_deleted(str(link))['ignored']
    nfo.write_text('changed')
    with pytest.raises(ValueError):
        trash.finish(item['id'])
    assert not link.exists() and nfo.read_text() == 'changed'
    nfo.unlink()
    trash.finish(item['id'])
    assert link.samefile(source) and nfo.read_text() == 'original'
    assert not trash.blocks_auto_import(source) and trash.list_items()['total'] == 0
    with session_scope() as session:
        assert session.get(MediaLink, str(link)).source_path == str(source)
        assert session.get(ScrapeSourceVideo, key(source)).links == [str(link)]


def test_trash_purge_keeps_source_and_allows_replacement(trash_media):
    from app.services import mediatrash as trash
    source, link = trash_media
    item = trash.move(str(link), False)
    trash.finish(item['id'], purge=True)
    assert not Path(item['trash_path']).exists()
    assert source.is_file() and trash.blocks_auto_import(source)
    source.rename(source.with_suffix('.old'))
    source.write_bytes(b'other')
    assert not trash.blocks_auto_import(source)


def test_trash_interrupted_move_is_recoverable(trash_media, monkeypatch):
    from app.services import mediatrash as trash
    source, link = trash_media
    link.with_suffix('.srt').write_text('subtitle')
    with monkeypatch.context() as patch:
        original = trash._transfer
        def interrupt(src, dst, stamp):
            if src == link:
                return original(src, dst, stamp)
            raise OSError('disk')
        patch.setattr(trash, '_transfer', interrupt)
        with pytest.raises(ValueError, match='回收中断'):
            trash.move(str(link), False)
    from app.database.models import DeletionRecord
    with session_scope() as session:
        audit = session.query(DeletionRecord).filter_by(action='trash', link_path=str(link)).one()
        assert audit.status == 'partial'
    item, = trash.list_items()['items']
    assert item['status'] == 'moving' and not link.exists()
    trash.finish(item['id'])
    assert link.samefile(source) and link.with_suffix('.srt').read_text() == 'subtitle'


def test_trash_rejects_watched_root(trash_media, monkeypatch):
    from app.services import mediatrash as trash
    source, link = trash_media
    monkeypatch.setattr(get_settings(), 'scrape_source_dirs', str(source.parent.parent))
    with pytest.raises(ValueError, match='重叠'):
        trash.move(str(link), False)
    assert link.samefile(source)


@pytest.mark.parametrize('retained', [False, True])
def test_delete_updates_inventory_and_protects_retained_source(trash_media, retained):
    from app.services import mediatrash as trash
    from app.database.models import ScrapeSourceVideo
    from app.services.scrapeinventory import key
    source, link = trash_media
    if retained:
        os.link(source, source.with_suffix('.old'))
    medialink.handle_media_deleted(str(link))
    assert source.exists() == retained and not link.exists()
    assert trash.blocks_auto_import(source) == retained
    with session_scope() as session:
        video = session.get(ScrapeSourceVideo, key(source))
        if retained:
            assert video.artifact_status == 'trashed' and not video.links
        else:
            assert video is None


def test_trash_api_requires_explicit_move_and_rechecks_identity(trash_media, configure):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.endpoints import get_current_user
    from app.api.endpoints.medialink import router
    source, link = trash_media
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: 'tester'
    client = TestClient(app)
    url = '/medialinks/trash'
    body = {'link_path': str(link)}
    preview = client.post(url, json=body).json()['data']
    assert preview['dry_run'] and link.exists()
    body['preview_id'] = preview['id']
    body['dry_run'] = False
    configure(medialink_delete_enabled=False)
    assert client.post(url, json=body).json()['code'] == 400 and link.exists()
    configure(medialink_delete_enabled=True)
    extra = link.with_suffix('.srt')
    extra.write_text('added')
    assert client.post(url, json=body).json()['code'] == 400 and link.exists()
    extra.unlink()
    item = client.post(url, json=body).json()['data']
    assert item['trash_path'] == preview['trash_path']
    assert client.get(url).json()['data']['items'] == [item]
    saved = Path(item['trash_path'])
    backup = saved.with_suffix('.bak')
    saved.rename(backup)
    saved.write_bytes(b'replaced')
    for action in ('purge', 'restore'):
        assert client.post(f"{url}/{item['id']}/{action}").json()['code'] == 400
    assert source.samefile(backup) and saved.read_bytes() == b'replaced'
    saved.unlink()
    backup.rename(saved)
    assert client.post(f"{url}/{item['id']}/restore").json()['code'] == 200
    assert link.samefile(source)
