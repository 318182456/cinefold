"""演员专用数据源。只读已登记的来源，不参与影片检索。"""
from loguru import logger
from sqlalchemy import select

from app.database.models import DataSource
from app.database.session import session_scope
from app.modules.ladysite import gfriends, graphis, wikidata
from app.modules.ladysite.base import SiteClient
from app.modules.ladysite.transport import FetchCancelled

PHOTOS = {'gfriends': gfriends, 'graphis': graphis}


def enabled(keys):
    with session_scope() as session:
        return list(session.scalars(select(DataSource.key).where(
            DataSource.key.in_(list(keys)), DataSource.enabled.is_(True), DataSource.deleted.is_(False)
        ).order_by(DataSource.priority, DataSource.key)))


def lookup(key, name):
    client = SiteClient.from_source(key)
    if client is None:
        return {}
    try:
        return (wikidata if key == 'wikidata' else PHOTOS[key]).fetch(name, client)
    except FetchCancelled:
        raise
    except Exception as exc:
        logger.warning(f'演员源 {key} 请求失败：{type(exc).__name__}')
        return {}


def first_photo(name):
    for key in enabled(PHOTOS):
        photo = lookup(key, name).get('photo')
        if photo:
            return photo
    return ''
