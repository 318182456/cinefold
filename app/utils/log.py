"""日志配置。

同时输出到控制台与文件，文件按天滚动，供 Web UI 的日志页读取。
"""
from __future__ import annotations

import os
import re
import sys
from collections import deque
from pathlib import Path

from loguru import logger

LOG_DIR = Path(os.getenv("LOG_DIR", "/data/logs"))
LOG_FILE = LOG_DIR / "cinefold.log"

CONSOLE_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan> - <level>{message}</level>"
)

FILE_FORMAT = "{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}"


def setup_loguru_logger(level: str = "") -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    level = (level or os.getenv("LOG_LEVEL", "INFO")).upper()

    logger.remove()
    logger.add(sys.stdout, format=CONSOLE_FORMAT, level=level, colorize=True)
    logger.add(
        LOG_FILE,
        format=FILE_FORMAT,
        level=level,
        rotation="00:00",
        retention="14 days",
        encoding="utf-8",
        enqueue=True,  # 调度器多线程写入需要
    )


_LOG_NAME = re.compile(r'cinefold(?:\.\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_\d+)?\.log')
_LEVELS = {'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'}


def _log_path(filename: str) -> Path:
    """只允许读取日志目录内的当前或滚动日志，不跟随外部链接。"""
    if not _LOG_NAME.fullmatch(filename):
        raise ValueError('日志文件名无效')
    path = LOG_DIR / filename
    if path.is_symlink() or path.resolve().parent != LOG_DIR.resolve():
        raise ValueError('日志文件路径无效')
    return path


def list_log_files() -> list[dict]:
    """列出仍保留的日志文件，不向页面暴露服务器绝对路径。"""
    files = []
    for path in LOG_DIR.glob('cinefold*.log'):
        if not _LOG_NAME.fullmatch(path.name) or path.is_symlink():
            continue
        try:
            if not path.is_file():
                continue
            info = path.stat()
        except OSError:
            continue
        files.append({'name': path.name, 'size': info.st_size,
                      'modified_at': info.st_mtime, 'current': path.name == LOG_FILE.name})
    return sorted(files, key=lambda item: (item['current'], item['name']), reverse=True)


def read_logs(lines: int = 200, keyword: str = '', filename: str = '', level: str = '') -> list[str]:
    """流式过滤后保留最后若干行，兼容当前日志和指定归档文件。"""
    if level and level not in _LEVELS:
        raise ValueError('日志级别无效')
    path = _log_path(filename or LOG_FILE.name)
    count = max(1, min(5000, int(lines)))
    needle = keyword.casefold()
    try:
        with path.open(encoding='utf-8', errors='replace') as stream:
            return list(deque((line.rstrip('\r\n') for line in stream
                               if (not needle or needle in line.casefold())
                               and (not level or re.search(r'\|\s*' + level + r'\s*\|', line))), maxlen=count))
    except FileNotFoundError:
        if filename:
            raise
        return []


# 只导出可枚举的诊断字段，避免异常堆栈、请求参数、路径、账号以及任意正文泄漏。
_RECORD = re.compile(r'(\d{4}-\d{2}-\d{2} \d\d:\d\d:\d\d) \|\s*(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s*\| ([\w.]+):[\w<>]+:(\d{1,6}) - (.*)')
_EVENTS = (
    ('存储身份变化', r'身份不一致|inode|filesystem_id'),
    ('没有写入权限', r'PermissionError|permission denied|权限不足'),
    ('空间不足', r'No space left|空间不足'),
    ('文件不存在', r'FileNotFoundError|No such file|文件不存在'),
    ('访问被拒绝', r'\b40[13]\b|Unauthorized|Forbidden'),
    ('请求限流', r'\b429\b|限流'),
    ('请求超时', r'timeout|timed out|超时'),
    ('连接异常', r'ConnectError|connection refused|SSL|EOF'),
    ('等待下载', r'下载中|未完成下载'),
    ('回收', r'回收站|回收'),
    ('删除复核', r'复核|联动删除'),
    ('番号未匹配', r'未识别番号|番号不匹配|取不到元数据'),
    ('翻译异常', r'翻译失败|翻译异常|译文不完整'),
    ('操作失败', r'异常|失败|error|failed'),
    ('跳过', r'跳过|skip'),
    ('完成', r'完成|成功'),
    ('开始', r'开始|启动'),
)
_AREAS = ('scrape', 'medialink', 'mediatrash', 'watchdir', 'emby', 'upgrade', 'wash',
          'actor', 'subtitle', 'translate', 'download', 'transmission', 'qbittorrent',
          'ptsite', 'ladysite', 'scheduler', 'agent', 'database', 'notify')


def diagnostic_report(rows, version):
    output = [f'Cinefold {version} 诊断日志', '时间 | 级别 | 模块 | 代码行 | 事件']
    for line in rows:
        match = _RECORD.fullmatch(line)
        if not match:
            continue
        stamp, level, module, number, message = match.groups()
        area = next((name for name in _AREAS if name in module.lower()), '其他')
        event = next((label for label, pattern in _EVENTS if re.search(pattern, message, re.I)), '常规记录')
        output.append(' | '.join([stamp.replace('-', '/'), level, area, number, event]))
    output.append(f'有效记录 {len(output)-2} 条，已省略原文及未识别行 {len(rows)-len(output)+2} 条。')
    return '\n'.join(output) + '\n'
