import asyncio
import json
import os
import shutil
from io import BytesIO
from threading import Event, Lock

import aiohttp
from PIL import Image
from nicegui import app, run, ui
from yt_dlp import YoutubeDL


APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOGO_PATH = os.path.join(APP_DIR, 'logo.png')
FAVICON_PATH = os.path.join(APP_DIR, 'logo.ico')
CONFIG_DIR = os.path.abspath(os.path.expanduser(os.environ.get('NICEYT_CONFIG_DIR', APP_DIR)))
ASSET_DIR = os.path.join(CONFIG_DIR, '.assets')
SETTINGS_FILE = os.path.join(CONFIG_DIR, 'settings.json')
THUMBNAIL_DIR = os.path.join(CONFIG_DIR, '.cache')
DEFAULT_DOWNLOAD_DIR = os.path.abspath(os.path.expanduser(
    os.environ.get('NICEYT_DOWNLOAD_DIR', os.path.join('~', 'Downloads'))
))


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding='utf-8') as settings_file:
            saved = json.load(settings_file)
            download_dir = saved.get('download_dir') or DEFAULT_DOWNLOAD_DIR
    except (OSError, ValueError, TypeError):
        download_dir = DEFAULT_DOWNLOAD_DIR
    return {'download_dir': os.path.abspath(os.path.expanduser(download_dir))}


os.makedirs(CONFIG_DIR, exist_ok=True)
settings = load_settings()
os.makedirs(settings['download_dir'], exist_ok=True)
os.makedirs(THUMBNAIL_DIR, exist_ok=True)
os.makedirs(ASSET_DIR, exist_ok=True)
_ = shutil.copyfile(LOGO_PATH, os.path.join(ASSET_DIR, 'logo.png'))

# Serve preview cache and bundled branding assets.
app.add_static_files('/thumbnails', THUMBNAIL_DIR)
app.add_static_files('/assets', ASSET_DIR)

# --- Shared state for async worker and UI ---
download_queue = asyncio.Queue()
pending_downloads = []
download_history = []
worker_running = False
active_download_state = None
active_download_snapshot = None
active_cancel_event = None
state_lock = Lock()
metadata_cache = {'url': None, 'info': None, 'formats': None}
thumbnail_fetch_task = None

dark_mode = ui.dark_mode(True)

with ui.dialog() as settings_dialog, ui.card().classes('w-full max-w-xl'):
    ui.label('Settings').classes('text-2xl font-semibold')
    ui.label('Choose where completed downloads are saved.').classes('text-gray-500')
    download_dir_input = ui.input(
        'Download location',
        value=settings['download_dir'],
        placeholder=DEFAULT_DOWNLOAD_DIR,
    ).classes('w-full')
    settings_status = ui.label('').classes('text-sm')
    with ui.row().classes('w-full justify-end gap-2'):
        reset_settings_button = ui.button('Use Default', icon='restart_alt').props('flat')
        ui.button('Close', on_click=settings_dialog.close).props('flat')
        save_settings_button = ui.button('Save', icon='save')

with ui.row().classes('w-full items-center justify-between mb-4'):
    with ui.row().classes('items-center gap-3'):
        ui.image('/assets/logo.png').classes('w-16 h-16 rounded-xl')
        with ui.column().classes('gap-0'):
            ui.label('NiceYT-DLP').classes('text-3xl font-bold')
            ui.label('a simple web frontend to yt-dlp').classes('text-base text-gray-500')
    with ui.row().classes('items-center gap-3'):
        ui.button('Settings', icon='settings', on_click=settings_dialog.open).props('flat')
        ui.switch('Dark mode', value=True, on_change=lambda e: dark_mode.enable() if e.value else dark_mode.disable())

with ui.column().classes('w-full max-w-4xl mx-auto gap-4'):
    with ui.card().classes('w-full'):
        ui.label('Download').classes('text-xl font-semibold')
        url_input = ui.input(
            'Paste a video URL here',
            placeholder='https://youtube.com/watch?v=...',
        ).classes('w-full')
        with ui.row().classes('w-full items-start gap-4 flex-wrap'):
            with ui.column().classes('gap-2 grow min-w-64'):
                ui.label('Type').classes('text-sm text-gray-500')
                media_type = ui.toggle(
                    {'Video': 'Video', 'Audio': 'Audio'},
                    value='Video',
                )
                quality_select = ui.select(
                    ['Best Quality', '4K', '2K', '1080p', '720p', '480p', '360p'],
                    value='Best Quality',
                    label='Quality',
                ).classes('w-full')
                download_button = ui.button('Download', icon='download').classes('w-full')

            with ui.column().classes('gap-1 w-80 max-w-full'):
                thumbnail_status = ui.label('Paste a video URL to load a preview.').classes(
                    'text-sm text-gray-500'
                )
                thumbnail_img = ui.image('').classes('w-full rounded').style('aspect-ratio: 16 / 9')

        ui.separator().classes('my-2')
        ui.label('Queue').classes('text-lg font-medium')
        queue_container = ui.column().classes('w-full gap-2')

        with ui.expansion('History', icon='history').classes('w-full'):
            history_container = ui.column().classes('w-full gap-2')

    with ui.card().classes('w-full'):
        ui.label('Progress').classes('text-xl font-semibold')
        progress_bar = ui.linear_progress(0, show_value=False).classes('w-full')
        status_label = ui.label('Waiting for download...').classes('text-lg font-medium')
        cancel_button = ui.button('Cancel Download', icon='cancel', color='negative')
        cancel_button.set_visibility(False)


def save_settings():
    raw_download_dir = download_dir_input.value.strip()
    if not raw_download_dir:
        settings_status.set_text('Enter a download location.')
        return
    download_dir = os.path.abspath(os.path.expanduser(raw_download_dir))
    try:
        os.makedirs(download_dir, exist_ok=True)
        if not os.path.isdir(download_dir):
            raise NotADirectoryError(download_dir)
        with open(SETTINGS_FILE, 'w', encoding='utf-8') as settings_file:
            json.dump({'download_dir': download_dir}, settings_file, indent=2)
    except OSError as e:
        settings_status.set_text(f'Could not save this location: {e}')
        return
    settings['download_dir'] = download_dir
    download_dir_input.set_value(download_dir)
    settings_status.set_text('Settings saved.')
    ui.notify(f'Download location saved: {download_dir}')


def use_default_download_dir():
    download_dir_input.set_value(DEFAULT_DOWNLOAD_DIR)
    settings_status.set_text('Click Save to use the default Downloads folder.')


save_settings_button.on('click', save_settings)
reset_settings_button.on('click', use_default_download_dir)


# Helper: fetch formats synchronously (yt-dlp is blocking)
def fetch_formats_sync(url):
    ydl_opts = {'quiet': True, 'skip_download': True}
    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        formats = info.get('formats', [])
    return info, formats

# Async wrapper to run blocking fetch in threadpool
async def fetch_formats(url):
    return await run.io_bound(fetch_formats_sync, url)

def quality_key(format_info, selected_type):
    if selected_type == 'Audio':
        return (
            format_info.get('abr') or 0,
            format_info.get('asr') or 0,
            format_info.get('filesize') or format_info.get('filesize_approx') or 0,
        )
    return (
        format_info.get('height') or 0,
        format_info.get('width') or 0,
        format_info.get('fps') or 0,
        format_info.get('tbr') or format_info.get('vbr') or 0,
        1 if format_info.get('acodec') != 'none' else 0,
        format_info.get('filesize') or format_info.get('filesize_approx') or 0,
    )


def matching_formats(formats, selected_type, quality):
    if selected_type == 'Audio':
        candidates = [
            f for f in formats
            if f.get('acodec') != 'none' and f.get('vcodec') == 'none'
        ]
        if quality != 'Best Quality':
            target_bitrate = int(quality.removesuffix('Kbps'))
            within_target = [f for f in candidates if (f.get('abr') or 0) <= target_bitrate]
            if within_target:
                candidates = within_target
    else:
        candidates = [f for f in formats if f.get('vcodec') != 'none']
        if quality != 'Best Quality':
            target_height = {
                '4K': 2160,
                '2K': 1440,
                '1080p': 1080,
                '720p': 720,
                '480p': 480,
                '360p': 360,
            }[quality]
            within_target = [f for f in candidates if (f.get('height') or 0) <= target_height]
            if within_target:
                candidates = within_target
    return sorted(
        candidates,
        key=lambda f: quality_key(f, selected_type),
        reverse=True,
    )



# Helper: set thumbnail image from URL (async)
async def set_thumbnail_from_url(url):
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    # Optionally resize to reasonable preview size
                    img = Image.open(BytesIO(data))
                    img.thumbnail((640, 360))
                    buf = BytesIO()
                    img.save(buf, format='PNG')
                    buf.seek(0)
                    b64 = buf.read()
                    thumbnail_img.set_source('data:image/png;base64,' + b64.encode('base64').decode('ascii') if False else None)
                    # NiceGUI's Image component accepts a URL or file path.
                    # To avoid base64 complexity, write a temp file and serve it.
                    tmp_path = os.path.join(THUMBNAIL_DIR, 'thumbnail_preview.png')
                    img.save(tmp_path, format='PNG')
                    thumbnail_img.set_source('/thumbnails/thumbnail_preview.png')
                else:
                    thumbnail_img.set_source('')
    except Exception:
        thumbnail_img.set_source('')

# NOTE: Some environments don't allow base64 easily; above writes a temp file to downloads and serves it.


async def load_thumbnail_preview(url):
    global metadata_cache
    await asyncio.sleep(0.5)
    if url != url_input.value.strip():
        return
    thumbnail_status.value = 'Loading preview...'
    try:
        info, formats = await fetch_formats(url)
        if url != url_input.value.strip():
            return
        metadata_cache = {'url': url, 'info': info, 'formats': formats}
        thumb_url = info.get('thumbnail')
        if thumb_url:
            await set_thumbnail_from_url(thumb_url)
            thumbnail_status.value = info.get('title') or 'Preview loaded'
        else:
            thumbnail_img.set_source('')
            thumbnail_status.value = 'No thumbnail available'
    except asyncio.CancelledError:
        raise
    except Exception as e:
        if url == url_input.value.strip():
            thumbnail_img.set_source('')
            thumbnail_status.value = f'Could not load preview: {e}'


def schedule_thumbnail_preview():
    global thumbnail_fetch_task, metadata_cache
    url = url_input.value.strip()
    metadata_cache = {'url': None, 'info': None, 'formats': None}
    if thumbnail_fetch_task and not thumbnail_fetch_task.done():
        thumbnail_fetch_task.cancel()
    if not url:
        thumbnail_img.set_source('')
        thumbnail_status.value = 'Paste a video URL to load a preview.'
        return
    thumbnail_fetch_task = asyncio.create_task(load_thumbnail_preview(url))


class DownloadLogger:
    def __init__(self, state):
        self.state = state

    def debug(self, message):
        if message.startswith('[download]'):
            self.state['status_text'] = message

    def warning(self, message):
        self.state['status_text'] = f'Warning: {message}'
        print(f'yt-dlp warning: {message}')

    def error(self, message):
        self.state['status_text'] = f'Error: {message}'
        print(f'yt-dlp error: {message}')


class DownloadCancelled(Exception):
    pass


def render_queue():
    queue_container.clear()
    with queue_container:
        if not pending_downloads:
            ui.label('No downloads queued.').classes('text-gray-500')
        for item in pending_downloads:
            with ui.row().classes('w-full items-center justify-between gap-2'):
                ui.label(item['title']).classes('grow')
                ui.label(f"{item['media_type']} · {item['quality']}").classes(
                    'text-sm text-gray-500'
                )


def render_history():
    history_container.clear()
    with history_container:
        if not download_history:
            ui.label('No completed downloads yet.').classes('text-gray-500')
        for item in reversed(download_history):
            with ui.row().classes('w-full items-center gap-2 flex-wrap'):
                with ui.column().classes('gap-0 grow min-w-48'):
                    ui.label(item['title']).classes('font-medium')
                    ui.link(item['url'], item['url'], new_tab=True).classes(
                        'text-xs text-gray-500 truncate max-w-md'
                    )
                    ui.label(f"{item['media_type']} · {item['quality']}").classes(
                        'text-xs text-gray-500'
                    )
                ui.button(
                    'Re-download',
                    icon='download',
                    on_click=lambda _, history_item=item: redownload(history_item),
                ).props('outline dense')


def reset_download_form():
    global metadata_cache
    metadata_cache = {'url': None, 'info': None, 'formats': None}
    url_input.set_value('')
    quality_select.set_value('Best Quality')
    thumbnail_img.set_source('')
    thumbnail_status.set_text('Paste a video URL to load a preview.')
    progress_bar.set_value(0)
    status_label.set_text('Waiting for download...')


def redownload(history_item):
    item = history_item.copy()
    item['download_dir'] = settings['download_dir']
    queue_download(item)
    ui.notify(f"Queued again: {item['title']}")


def queue_download(item):
    pending_downloads.append(item)
    render_queue()
    download_queue.put_nowait(item)
    status_label.value = f"Queued {item['quality']} {item['media_type'].lower()}"
    ensure_worker()


render_queue()
render_history()


# Progress hook that will be called from worker thread; it must update shared state
def make_progress_hook(state, cancel_event):
    def progress_hook(d):
        global active_download_snapshot
        if cancel_event.is_set():
            raise DownloadCancelled('Download cancelled by user')
        # d is a dict with keys like status, downloaded_bytes, total_bytes, speed, eta
        status = d.get('status')
        if status == 'downloading':
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            downloaded = d.get('downloaded_bytes', 0)
            speed = d.get('speed') or 0
            mb_s = speed / (1024 * 1024) if speed else 0
            with state_lock:
                state['progress'] = (downloaded / total) if total else 0
                state['percent'] = (downloaded / total * 100) if total else 0
                state['speed'] = mb_s
                state['eta'] = d.get('eta')
                state['status_text'] = f"{state['percent']:.1f}% — {mb_s:.2f} MB/s — ETA {state['eta']}s"
                active_download_snapshot = state.copy()
        elif status == 'finished':
            with state_lock:
                state['progress'] = 1.0
                state['percent'] = 100.0
                state['speed'] = 0
                state['eta'] = 0
                state['status_text'] = 'Finished'
                active_download_snapshot = state.copy()
    return progress_hook



# Worker: runs in background, processes queue items
async def download_worker():
    global worker_running, active_download_state, active_download_snapshot, active_cancel_event
    status_label.value = 'Download worker started'
    try:
        while not download_queue.empty():
            item = await download_queue.get()

            url = item['url']
            fmt = item['format']
            title = item.get('title') or 'download'
            download_dir = item['download_dir']
            if item in pending_downloads:
                pending_downloads.remove(item)
                render_queue()
            state = {'progress': 0.0, 'percent': 0.0, 'speed': 0.0, 'eta': None, 'status_text': 'Queued'}
            cancel_event = Event()
            active_download_state = state
            active_download_snapshot = state.copy()
            active_cancel_event = cancel_event

            outtmpl = os.path.join(download_dir, '%(title)s.%(ext)s')
            ydl_opts = {
                'format': fmt,
                'outtmpl': outtmpl,
                'progress_hooks': [make_progress_hook(state, cancel_event)],
                'logger': DownloadLogger(state),
                'quiet': False,
                'noprogress': True,
                'socket_timeout': 30,
                'retries': 3,
                'fragment_retries': 3,
                'js_runtimes': {'deno': {}, 'node': {}},
                'remote_components': ['ejs:github'],
            }

            try:
                status_label.value = f'Downloading: {title}'

                def run_download():
                    with YoutubeDL(ydl_opts) as ydl:
                        result = ydl.download([url])
                        if result != 0:
                            raise RuntimeError(f'yt-dlp exited with status {result}')

                await run.io_bound(run_download)
                state['status_text'] = 'Completed'
                download_history.append(item.copy())
                render_history()
                reset_download_form()
            except Exception as e:
                if cancel_event.is_set():
                    state['status_text'] = 'Cancelled'
                    print(f'Download cancelled: {title}')
                    for suffix in ('.part', '.ytdl'):
                        for filename in os.listdir(download_dir):
                            if filename.endswith(suffix):
                                try:
                                    os.remove(os.path.join(download_dir, filename))
                                except OSError:
                                    pass
                else:
                    state['status_text'] = f'Error: {e}'
                    print(f'Download failed for {title}: {e!r}')
            finally:
                download_queue.task_done()
                progress_bar.value = state['progress']
                status_label.value = state['status_text']
                active_download_state = None
                active_download_snapshot = None
                active_cancel_event = None
                cancel_button.set_visibility(False)
                await asyncio.sleep(0.1)
    finally:
        active_download_state = None
        active_download_snapshot = None
        active_cancel_event = None
        worker_running = False
        if not download_queue.empty():
            ensure_worker()

# Start worker if not running
def ensure_worker():
    global worker_running
    if not worker_running:
        worker_running = True
        asyncio.get_running_loop().create_task(download_worker())

async def on_download():
    url = url_input.value.strip()
    if not url:
        ui.notify('Enter a URL first')
        return

    selected_type = media_type.value
    quality = quality_select.value
    download_button.disable()
    status_label.value = 'Fetching available formats...'
    try:
        if metadata_cache['url'] == url:
            info = metadata_cache['info']
            formats = metadata_cache['formats']
        else:
            info, formats = await fetch_formats(url)
        candidates = matching_formats(formats, selected_type, quality)
        if not candidates:
            ui.notify(f'No matching {selected_type.lower()} format found', type='negative')
            status_label.value = 'No matching format found'
            return

        selected = candidates[0]
        format_id = selected['format_id']
        if selected_type == 'Video' and selected.get('acodec') == 'none':
            fmt = f'{format_id}+bestaudio/{format_id}'
        else:
            fmt = format_id

        thumb_url = info.get('thumbnail')
        if thumb_url:
            await set_thumbnail_from_url(thumb_url)
        else:
            thumbnail_img.set_source('')

        title = info.get('title') or url
        item = {
            'url': url,
            'format': fmt,
            'title': title,
            'media_type': selected_type,
            'quality': quality,
            'download_dir': settings['download_dir'],
        }
        queue_download(item)
        ui.notify(f'Downloading: {title}')
    except Exception as e:
        status_label.value = 'Could not prepare download'
        ui.notify(f'Error preparing download: {e}', type='negative')
    finally:
        download_button.enable()


def on_cancel_download():
    if active_cancel_event and not active_cancel_event.is_set():
        active_cancel_event.set()
        cancel_button.disable()
        status_label.value = 'Cancelling download...'


def update_quality_options():
    if media_type.value == 'Audio':
        options = ['Best Quality', '320Kbps', '256Kbps', '128Kbps']
    else:
        options = ['Best Quality', '4K', '2K', '1080p', '720p', '480p', '360p']
    quality_select.set_options(options, value='Best Quality')


url_input.on_value_change(schedule_thumbnail_preview)
media_type.on_value_change(update_quality_options)
download_button.on('click', on_download)
cancel_button.on('click', on_cancel_download)


# This timer is created in the page's client context, so UI updates are delivered
# to the connected browser while yt-dlp writes progress from its worker thread.
def update_download_ui():
    with state_lock:
        state = active_download_snapshot.copy() if active_download_snapshot else None
    if state:
        cancel_button.enable()
        cancel_button.set_visibility(True)
        progress_bar.set_value(state['progress'])
        status_label.set_text(state['status_text'])



ui.timer(0.25, update_download_ui)



# Run NiceGUI
if __name__ == '__main__':
    ui.run(
        title='NiceYT-DLP',
        favicon=FAVICON_PATH,
        host=os.environ.get('NICEYT_HOST', '0.0.0.0'),
        port=int(os.environ.get('NICEYT_PORT', '8080')),
        reload=False,
    )
