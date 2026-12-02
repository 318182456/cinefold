"""Emby 删除回调处理完毕后发送结果。"""

from html import escape
from pathlib import PurePosixPath

from loguru import logger

from app.modules.notify import get_notifiers
from app.modules.notify.telegram import TelegramNotifier


def _filename(path: str) -> str:
    return ' '.join(PurePosixPath(path.replace('\\', '/')).name.split())[:255]


def send_emby_delete_result(link_path: str, result: dict) -> None:
    filename = _filename(link_path)
    if result.get('failed'):
        text = f'Emby 联动删除处理异常\n{filename}\n请在 cinefold 删除历史中核对结果。'
    elif result.get('blocked'):
        text = f'Emby 联动删除已拦截\n{filename}\n{result["reason"]}'
    else:
        error_count = len(result['errors'])
        title = 'Emby 联动删除有错误' if error_count else 'Emby 联动删除完成'
        text = (
            f'{title}\n{filename}\n'
            f'已删文件 {len(result["files_deleted"])} 个，种子任务 {len(result["torrents_deleted"])} 个，'
            f'刮削附属 {len(result["sidecars_deleted"])} 项。'
        )
        if result['torrents_kept']:
            text += f'\n保留做种 {len(result["torrents_kept"])} 个。'
        if len(result['links_deleted']) > 1:
            parts = '、'.join(_filename(path)[:100] for path in result['links_deleted'][:5])
            text += f'\n分集范围共 {len(result["links_deleted"])} 段，{parts}'
        if error_count:
            text += f'\n有 {error_count} 项错误，详情见 cinefold 删除历史。'

    try:
        notifiers = get_notifiers()
    except Exception as exc:
        logger.warning(f'无法加载 Emby 删除通知渠道（{type(exc).__name__}）')
        return
    for notifier in notifiers:
        try:
            message = escape(text, quote=False) if isinstance(notifier, TelegramNotifier) else text
            if notifier.send_text_message(message):
                continue
        except Exception as exc:
            logger.warning(f'Emby 删除通知发送异常（{type(notifier).__name__}，{type(exc).__name__}）')
        else:
            logger.warning(f'Emby 删除通知发送失败（{type(notifier).__name__}）')
