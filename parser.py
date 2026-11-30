from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime
from getpass import getpass
from pathlib import Path
from typing import Dict, List, Optional

import requests
from bs4 import BeautifulSoup
from telethon import TelegramClient
from telethon.errors import ChannelPrivateError, FloodWaitError, SessionPasswordNeededError
from telethon.tl.types import PeerChannel
from telethon.utils import get_peer_id


DEFAULT_CONFIG = {
    'telegram_api_id': None,
    'telegram_api_hash': '',
    'telegram_phone': '',
    'vk_token': '',
    'ok_application_key': '',
    'ok_access_token': '',
    'ok_session_secret_key': '',
    'ok_application_secret_key': '',
    'ok_application_id': '',
}


def write_json_atomic(filename, data):
    """Не оставляет обрезанный JSON, если запись прервалась."""
    path = Path(filename)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=path.resolve().parent, delete=False
        ) as stream:
            temporary = stream.name
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def parse_count(value) -> Optional[int]:
    """Ноль допустим; отсутствие счётчика, bool и дробные значения — нет."""
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and re.fullmatch(r'[0-9]+', value.strip()):
        return int(value.strip())
    return None


def make_result(link: str, platform: str, views=None, error=None) -> Dict:
    result = {
        'link': link,
        'platform': platform,
        'views': views,
        'status': 'ok' if views is not None else 'unavailable',
    }
    if error:
        result['error'] = error
    return result


def unavailable_results(posts: List[Dict], platform: str, error: str) -> List[Dict]:
    return [make_result(post['original_link'], platform, error=error) for post in posts]


def parse_url(link: str):
    url = urllib.parse.urlsplit(link if '://' in link else 'https://' + link)
    if (
        url.scheme.lower() not in ('http', 'https')
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.port not in (None, 80, 443)
    ):
        raise ValueError('Неподдерживаемый URL')
    return url


def host_matches(host: str, domains) -> bool:
    return any(host == domain or host.endswith('.' + domain) for domain in domains)


class ConfigError(ValueError):
    """Некорректная или недоступная конфигурация."""


class ConfigManager:
    """Менеджер конфигурации для хранения данных."""

    def __init__(self, initial_config=None, config_file='config.json'):
        self.config_file = config_file
        self.config = {}
        self.initial_config = initial_config or {}
        self.load_config()
        self._merge_initial_config()

    def _merge_initial_config(self):
        updated = False
        for key, value in self.initial_config.items():
            if key not in self.config or (not self.config.get(key) and value):
                self.config[key] = value
                updated = True
        if updated:
            self.save_config()

    def load_config(self):
        try:
            with open(self.config_file, 'r', encoding='utf-8-sig') as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return
        except json.JSONDecodeError as error:
            raise ConfigError(
                f'Некорректный JSON в {self.config_file}: '
                f'строка {error.lineno}, столбец {error.colno}. Файл не изменён.'
            ) from error
        except (OSError, UnicodeError) as error:
            raise ConfigError(f'Не удалось прочитать {self.config_file}.') from error
        if not isinstance(data, dict):
            raise ConfigError(f'{self.config_file} должен содержать JSON-объект. Файл не изменён.')
        self.config = data
        print(f'✓ Конфигурация загружена из {self.config_file}')

    def save_config(self):
        try:
            write_json_atomic(self.config_file, self.config)
        except OSError as error:
            raise ConfigError(f'Не удалось сохранить {self.config_file}.') from error
        print(f'✓ Конфигурация сохранена в {self.config_file}')

    def get(self, key, default=None):
        return self.config.get(key, default)

    def set(self, key, value):
        self.update({key: value})

    def update(self, values):
        previous = self.config.copy()
        self.config.update(values)
        try:
            self.save_config()
        except ConfigError:
            self.config = previous
            raise

    def _has_strings(self, *keys):
        return all(isinstance(self.get(key), str) and self.get(key).strip() for key in keys)

    def has_telegram_creds(self):
        api_id = parse_count(self.get('telegram_api_id'))
        return bool(api_id and self._has_strings('telegram_api_hash', 'telegram_phone'))

    def has_vk_token(self):
        return self._has_strings('vk_token')

    def has_ok_creds(self):
        return self._has_strings('ok_application_key', 'ok_access_token') and (
            self._has_strings('ok_session_secret_key')
            or self._has_strings('ok_application_secret_key')
        )

    def print_config_summary(self):
        print('\nТекущая конфигурация:')
        for label, ready in (
            ('VK токен', self.has_vk_token()),
            ('Telegram данные', self.has_telegram_creds()),
            ('OK.ru данные', self.has_ok_creds()),
        ):
            print(f"  {label}: {'✓ установлены' if ready else '✗ отсутствуют или неполны'}")


class SocialMediaParser:
    """Читает ссылки и извлекает идентификаторы постов."""

    def __init__(self, config: ConfigManager):
        self.config = config
        self.unrecognized_links = []
        self.link_read_failed = False

    def read_links_from_file(self, filename: str = 'links.txt') -> List[str]:
        self.link_read_failed = False
        for encoding in ('utf-8-sig', 'utf-8', 'cp1251', 'latin-1'):
            try:
                with open(filename, 'r', encoding=encoding) as stream:
                    links = [
                        line.strip() for line in stream
                        if line.strip() and not line.lstrip().startswith('#')
                    ]
                print(f'Файл прочитан в кодировке {encoding}, найдено {len(links)} ссылок.')
                return links
            except UnicodeDecodeError:
                continue
            except OSError:
                self.link_read_failed = True
                print(f"Не удалось открыть '{filename}'. Проверьте наличие файла и права доступа.")
                return []
        self.link_read_failed = True
        print(f"Не удалось определить кодировку '{filename}'.")
        return []

    def extract_post_ids(self, links: List[str]) -> Dict[str, List[Dict]]:
        posts = {'vk': [], 'telegram': [], 'ok': []}
        self.unrecognized_links = []
        for original_link in links:
            link = original_link.strip()
            platform = None
            try:
                if re.fullmatch(r'wall-?\d+_\d+', link, re.IGNORECASE):
                    platform = 'vk'
                else:
                    host = parse_url(link).hostname.lower()
                    if host_matches(host, ('vk.com', 'vk.ru')):
                        platform = 'vk'
                    elif host in ('t.me', 'telegram.me', 'www.t.me', 'www.telegram.me'):
                        platform = 'telegram'
                    elif host_matches(host, ('ok.ru',)):
                        platform = 'ok'
                if platform:
                    previous_count = len(posts[platform])
                    getattr(self, f'_extract_{platform}_post')(link, original_link, posts[platform])
                    if len(posts[platform]) > previous_count:
                        continue
            except ValueError:
                pass
            self.unrecognized_links.append(original_link)
            print(f'Не удалось распознать ссылку: {original_link}')
        return posts

    def _extract_vk_post(self, link: str, original_link: str, vk_posts: List[Dict]):
        if link.lower().startswith('wall'):
            candidates = [link]
        else:
            url = parse_url(link)
            query = urllib.parse.parse_qs(url.query)
            candidates = [urllib.parse.unquote(url.path).strip('/')]
            candidates.extend(query.get('w', []))
            candidates.extend(query.get('z', []))
        for candidate in candidates:
            match = re.fullmatch(
                r'(?:wall)?(-?[1-9]\d*)_([1-9]\d*)', candidate.split('/')[0], re.IGNORECASE
            )
            if match:
                vk_posts.append({
                    'post_id': f'{match.group(1)}_{match.group(2)}',
                    'original_link': original_link,
                })
                return

    def _extract_telegram_post(self, link: str, original_link: str, telegram_posts: List[Dict]):
        path = urllib.parse.unquote(parse_url(link).path).strip('/')
        # Приватная ссылка должна проверяться раньше username/message_id.
        private = re.fullmatch(r'c/([1-9]\d*)/(?:[1-9]\d*/)?([1-9]\d*)', path)
        if private:
            channel = str(get_peer_id(PeerChannel(int(private.group(1)))))
            message_id = int(private.group(2))
        else:
            public = re.fullmatch(
                r'(?:s/)?@?([A-Za-z][A-Za-z0-9_]*)/(?:[1-9]\d*/)?([1-9]\d*)', path
            )
            if not public or public.group(1).lower() in ('c', 's'):
                return
            channel = public.group(1).lower()
            message_id = int(public.group(2))
        telegram_posts.append({
            'channel': channel,
            'message_id': message_id,
            'original_link': original_link,
        })

    def _extract_ok_post(self, link: str, original_link: str, ok_posts: List[Dict]):
        url = parse_url(link)
        path = urllib.parse.unquote(url.path).strip('/')
        patterns = (
            (r'group/([1-9]\d*)/(?:topic|status)/([1-9]\d*)', 'group'),
            (r'profile/([1-9]\d*)/(?:topic|status)/([1-9]\d*)', 'profile'),
            (r'group([1-9]\d*)/(?:topic|status)/([1-9]\d*)', 'group'),
            (r'([\w.-]+)/(?:topic|status)/([1-9]\d*)', 'unknown'),
        )
        for pattern, group_type in patterns:
            match = re.fullmatch(pattern, path)
            if match:
                group, topic_id = match.groups()
                break
        else:
            match = re.fullmatch(r'(?:topic|status)/([1-9]\d*)', path)
            if not match:
                return
            group, topic_id, group_type = None, match.group(1), 'unknown'
        ok_posts.append({
            'group': group,
            'topic_id': topic_id,
            'group_type': group_type,
            'original_link': original_link,
            'url': urllib.parse.urlunsplit(('https', 'ok.ru', url.path, '', '')),
        })


class VKParser:
    """Получает просмотры VK через wall.getById."""

    def __init__(self, config: ConfigManager):
        self.config = config
        self.api_token = None
        self.session = requests.Session()
        self.session.headers.update({'Accept': 'application/json'})

    def setup_token(self):
        print('\nДля VK требуется API-токен с доступом к wall.getById.')
        token = getpass('Введите ваш VK API токен (ввод скрыт): ').strip()
        if token:
            self.config.set('vk_token', token)

    def get_views(self, vk_posts: List[Dict]) -> tuple[int, List[Dict]]:
        if not vk_posts:
            return 0, []
        if not self.config.has_vk_token():
            self.setup_token()
        if not self.config.has_vk_token():
            return 0, unavailable_results(vk_posts, 'vk', 'VK API токен не установлен.')
        self.api_token = self.config.get('vk_token').strip()
        details = []
        batch_size = 25
        print(f'\nПолучаю просмотры для {len(vk_posts)} VK постов...')
        for offset in range(0, len(vk_posts), batch_size):
            if offset:
                time.sleep(0.35)
            batch = vk_posts[offset:offset + batch_size]
            try:
                # Токен передаётся в теле POST, а не в URL запроса.
                response = self.session.post(
                    'https://api.vk.com/method/wall.getById',
                    data={
                        'access_token': self.api_token,
                        'v': '5.199',
                        'posts': ','.join(post['post_id'] for post in batch),
                        'extended': 0,
                    },
                    timeout=10,
                )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError('Некорректный ответ VK API')
                if 'error' in data:
                    error = data['error']
                    code = error.get('error_code', '?') if isinstance(error, dict) else '?'
                    details.extend(unavailable_results(batch, 'vk', f'Ошибка VK API: код {code}.'))
                    continue
                items = data.get('response')
                if isinstance(items, dict):
                    items = items.get('items')
                if not isinstance(items, list):
                    raise ValueError('Некорректный ответ VK API')
                counts = {}
                for post in items:
                    if not isinstance(post, dict):
                        continue
                    counter = post.get('views')
                    if isinstance(counter, dict):
                        counts[f"{post.get('owner_id')}_{post.get('id')}"] = parse_count(
                            counter.get('count')
                        )
                for post in batch:
                    views = counts.get(post['post_id'])
                    details.append(make_result(
                        post['original_link'], 'vk', views,
                        'Пост или счётчик просмотров недоступен.' if views is None else None,
                    ))
            except (requests.RequestException, ValueError) as error:
                # Ошибка одного батча не уничтожает уже полученные результаты.
                details.extend(unavailable_results(
                    batch, 'vk', f'Ошибка запроса VK: {type(error).__name__}.',
                ))
        return sum(item['views'] or 0 for item in details), details


class TelegramParser:
    """Получает просмотры сообщений через пользовательскую сессию Telethon."""

    MAX_FLOOD_RETRIES = 3

    def __init__(self, config: ConfigManager):
        self.config = config
        self.api_id = None
        self.api_hash = None
        self.phone = None
        self.session_name = 'telegram_session'
        self.client = None
        self._entities = {}
        self._dialogs_loaded = False

    def setup_credentials(self):
        print('\nПолучите API ID и API Hash на https://my.telegram.org.')
        api_id = parse_count(input('Введите Telegram API ID: ').strip())
        api_hash = getpass('Введите Telegram API Hash (ввод скрыт): ').strip()
        phone = input('Введите номер телефона с кодом страны: ').strip()
        if not api_id or not api_hash or not phone:
            print('✗ API ID должен быть положительным целым числом; все поля обязательны.')
            return False
        self.config.update({
            'telegram_api_id': api_id,
            'telegram_api_hash': api_hash,
            'telegram_phone': phone,
        })
        return True

    async def _connect(self):
        try:
            self.client = TelegramClient(
                self.session_name, self.api_id, self.api_hash, flood_sleep_threshold=0,
            )
            await self.client.connect()
            if not await self.client.is_user_authorized():
                # Существующий, но неавторизованный файл сессии не нужно удалять.
                await self.client.send_code_request(self.phone)
                code = input('Введите код подтверждения Telegram: ').strip()
                try:
                    await self.client.sign_in(self.phone, code)
                except SessionPasswordNeededError:
                    password = getpass('Введите пароль двухфакторной аутентификации: ')
                    await self.client.sign_in(password=password)
            print('✓ Подключились к Telegram')
            return True
        except Exception as error:
            print(f'Ошибка подключения к Telegram: {type(error).__name__}.')
            return False

    async def _get_channel_entity(self, channel):
        channel = str(channel)
        if channel in self._entities:
            return self._entities[channel]
        numeric = re.fullmatch(r'-?\d+', channel) is not None
        peer = int(channel) if numeric else '@' + channel.lstrip('@')
        try:
            entity = await self.client.get_entity(peer)
        except ValueError:
            if not numeric or peer >= -1000000000000 or self._dialogs_loaded:
                raise
            # Сначала заполняем кэш доступных аккаунту диалогов, не вступая в каналы.
            await self.client.get_dialogs()
            self._dialogs_loaded = True
            entity = await self.client.get_entity(peer)
        self._entities[channel] = entity
        return entity

    async def get_views_async(self, telegram_posts: List[Dict]) -> tuple[int, List[Dict]]:
        if not telegram_posts:
            return 0, []
        if not self.config.has_telegram_creds() and not self.setup_credentials():
            return 0, unavailable_results(telegram_posts, 'telegram', 'Не настроены данные Telegram.')
        self.api_id = int(self.config.get('telegram_api_id'))
        self.api_hash = self.config.get('telegram_api_hash').strip()
        self.phone = self.config.get('telegram_phone').strip()
        self._entities = {}
        self._dialogs_loaded = False
        details = []
        try:
            if not await self._connect():
                return 0, unavailable_results(telegram_posts, 'telegram', 'Не удалось подключиться к Telegram.')
            for index, post in enumerate(telegram_posts):
                retries = 0
                while True:
                    try:
                        entity = await self._get_channel_entity(post['channel'])
                        message = await self.client.get_messages(entity, ids=post['message_id'])
                        views = parse_count(getattr(message, 'views', None))
                        result = make_result(
                            post['original_link'], 'telegram', views,
                            'Сообщение или счётчик просмотров недоступен.' if views is None else None,
                        )
                        break
                    except FloodWaitError as error:
                        if retries >= self.MAX_FLOOD_RETRIES:
                            # После исчерпания повторов больше не отправляем запросы в этом запуске.
                            details.extend(unavailable_results(
                                telegram_posts[index:], 'telegram',
                                f'Лимит Telegram: повторите запуск не раньше чем через {error.seconds} с.',
                            ))
                            return sum(item['views'] or 0 for item in details), details
                        retries += 1
                        print(f'Лимит Telegram. Ожидание {error.seconds} с., повтор того же сообщения...')
                        await asyncio.sleep(error.seconds)
                    except ChannelPrivateError:
                        result = make_result(
                            post['original_link'], 'telegram', error='Нет доступа к приватному каналу.',
                        )
                        break
                    except Exception as error:
                        result = make_result(
                            post['original_link'], 'telegram',
                            error=f'Ошибка получения сообщения: {type(error).__name__}.',
                        )
                        break
                details.append(result)
                if index < len(telegram_posts) - 1:
                    await asyncio.sleep(1)
        finally:
            if self.client is not None:
                try:
                    await self.client.disconnect()
                except Exception as error:
                    print(f'Ошибка отключения Telegram: {type(error).__name__}.')
        return sum(item['views'] or 0 for item in details), details

    def get_views(self, telegram_posts: List[Dict]) -> tuple[int, List[Dict]]:
        return asyncio.run(self.get_views_async(telegram_posts))


class OKParser:
    """Использует только счётчики просмотров конкретного топика, а не оценки."""

    TOPIC_ATTRIBUTES = ('data-topic-id', 'data-mediatopic-id', 'data-media-topic-id')
    VIEW_ATTRIBUTES = ('data-views', 'data-view-count', 'data-views-count', 'data-viewcount')
    VIEW_CLASSES = {
        'views', 'views-count', 'view-count', 'views_count', 'view_count',
        'topic-views', 'post-views', 'media-topic_views', 'media-topic_views-count',
    }

    def __init__(self, config: ConfigManager):
        self.config = config
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'views-parser/2.1 (+https://github.com/SnowMenchik/parser)',
            'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.8',
        })
        self.application_key = None
        self.access_token = None
        self.session_secret_key = None
        self.application_secret_key = None
        self.application_id = None
        self.cache = {}
        self._credentials_checked = False
        self._last_request = None
        self._requests_blocked = False
        self._load_api_credentials()

    def _load_api_credentials(self):
        for attribute in (
            'application_key', 'access_token', 'session_secret_key',
            'application_secret_key', 'application_id',
        ):
            value = self.config.get('ok_' + attribute, '')
            setattr(self, attribute, value.strip() if isinstance(value, str) else '')

    def setup_api_credentials(self):
        self._load_api_credentials()
        if self.config.has_ok_creds():
            return
        print('\nOK API необязателен. Для mediatopic.getByIds нужны сессия и право VALUABLE_ACCESS.')
        choice = input('Хотите ввести данные API OK.ru? (y/n): ').strip().lower()
        if choice not in ('y', 'yes', 'д', 'да'):
            print('Будет использован только публичный HTML; счётчик может быть недоступен.')
            return
        app_key = input('Введите Application Key: ').strip()
        token = getpass('Введите Access Token (обязательно): ').strip()
        session_secret = getpass('Введите Session Secret Key (пусто, если есть только секрет приложения): ').strip()
        app_secret = ''
        if not session_secret:
            app_secret = getpass('Введите Application Secret Key: ').strip()
        if not app_key or not token or not (session_secret or app_secret):
            print('✗ Данные неполны; будет использован только публичный HTML.')
            return
        self.config.update({
            'ok_application_key': app_key,
            'ok_access_token': token,
            'ok_session_secret_key': session_secret,
            'ok_application_secret_key': app_secret,
        })
        self._load_api_credentials()

    def get_views(self, ok_posts: List[Dict]) -> tuple[int, List[Dict]]:
        if not ok_posts:
            return 0, []
        if not self._credentials_checked:
            self.setup_api_credentials()
            self._credentials_checked = True
        # Кэш действует только в пределах одного сбора статистики.
        self.cache = {}
        self._requests_blocked = False
        self._last_request = None
        details = []
        for post in ok_posts:
            topic_id = post['topic_id']
            if topic_id in self.cache:
                views = self.cache[topic_id]
            else:
                views = self._try_all_methods(post)
                if views is not None:
                    self.cache[topic_id] = views
            error = None
            if views is None:
                error = (
                    'Сервер ограничил доступ; запросы остановлены.' if self._requests_blocked
                    else 'Достоверный счётчик просмотров этого поста недоступен.'
                )
            details.append(make_result(post['original_link'], 'ok', views, error))
        return sum(item['views'] or 0 for item in details), details

    def _request(self, method, url, **kwargs):
        if self._requests_blocked:
            return None
        if self._last_request is not None:
            time.sleep(max(0, 2 - (time.monotonic() - self._last_request)))
        try:
            response = getattr(self.session, method)(
                url, timeout=15, allow_redirects=False, **kwargs,
            )
            if response.status_code in (401, 403, 429):
                self._requests_blocked = True
                return None
            # Не следуем на страницы входа или на другие сайты.
            if not 200 <= response.status_code < 300:
                return None
            return response
        except requests.RequestException as error:
            print(f'Ошибка запроса OK.ru: {type(error).__name__}.')
            return None
        finally:
            self._last_request = time.monotonic()

    def _try_all_methods(self, ok_post: Dict) -> Optional[int]:
        if self.config.has_ok_creds():
            views = self._get_views_via_api_alternative(ok_post)
            if views is not None:
                return views
        if self._requests_blocked:
            return None
        views = self._get_views_via_advanced_parsing(ok_post)
        if views is not None or self._requests_blocked:
            return views
        return self._get_views_via_mobile_version(ok_post)

    def _get_views_via_api_alternative(self, ok_post: Dict) -> Optional[int]:
        params = {
            'application_key': self.application_key,
            'access_token': self.access_token,
            'format': 'json',
            'method': 'mediatopic.getByIds',
            'topic_ids': str(ok_post['topic_id']),
            'fields': 'media_topic.id,media_topic.views_count',
        }
        try:
            params['sig'] = self._generate_signature(params)
            response = self._request('post', 'https://api.ok.ru/fb.do', data=params)
            if response is None:
                return None
            data = response.json()
            if not isinstance(data, dict) or 'error_code' in data:
                return None
            # В ответе есть также видео, фотографии и пользователи: их не учитываем.
            topics = list(data.get('media_topics') or [])
            entities = data.get('entities')
            if isinstance(entities, dict):
                topics.extend(entities.get('media_topics') or [])
            values = [
                parse_count(topic.get('views_count')) for topic in topics
                if isinstance(topic, dict) and str(topic.get('id')) == str(ok_post['topic_id'])
            ]
            return self._consistent_count(values)
        except (ValueError, TypeError):
            return None

    def _generate_signature(self, params: Dict) -> str:
        secret = self.session_secret_key
        if not secret:
            if not self.application_secret_key:
                raise ValueError('Не задан секрет OK API')
            token = params.get('access_token')
            secret = (
                hashlib.md5((token + self.application_secret_key).encode('utf-8')).hexdigest()
                if token else self.application_secret_key
            )
        # access_token, session_key и сама sig не участвуют в подписи.
        values = ''.join(
            f'{key}={value}' for key, value in sorted(params.items())
            if key not in ('access_token', 'session_key', 'sig') and value is not None
        )
        return hashlib.md5((values + secret).encode('utf-8')).hexdigest()

    @staticmethod
    def _consistent_count(values) -> Optional[int]:
        counts = {value for value in values if value is not None}
        return next(iter(counts)) if len(counts) == 1 else None

    @staticmethod
    def _parse_display_count(text) -> Optional[int]:
        if not isinstance(text, str):
            return None
        number = r'(?:[0-9]{1,3}(?:[\s,][0-9]{3})+|[0-9]+)'
        text = text.strip()
        patterns = (
            rf'({number})',
            rf'({number})\s*(?:просмотр(?:а|ов)?|views?)',
            rf'(?:просмотр(?:ы|ов)?|views?)\s*[:;]?\s*({number})',
        )
        for pattern in patterns:
            match = re.fullmatch(pattern, text, re.IGNORECASE)
            if match:
                return int(re.sub(r'[\s,]', '', match.group(1)))
        # Сокращения вроде 1,2K — округлённые значения, не точный счётчик.
        return None

    @classmethod
    def _tag_topic_id(cls, tag):
        for attribute in cls.TOPIC_ATTRIBUTES:
            if tag.has_attr(attribute):
                return str(tag[attribute])
        match = re.fullmatch(r'(?:topic|mediatopic)[_-](\d+)', str(tag.get('id', '')))
        return match.group(1) if match else None

    @classmethod
    def _belongs_to_topic(cls, tag, scope, topic_id):
        current = tag
        while current is not None:
            identity = cls._tag_topic_id(current)
            if identity is not None and identity != topic_id:
                return False
            classes = current.get('class', [])
            if (
                current.name in ('video', 'audio', 'iframe', 'script', 'style')
                or current.has_attr('data-video-id')
                or current.has_attr('data-photo-id')
                or any(re.match(r'(?:video|photo|movie)(?:[-_]|$)', item) for item in classes)
                or str(current.get('itemtype', '')).endswith(('VideoObject', 'ImageObject'))
            ):
                return False
            if current is scope:
                return True
            current = current.parent
        return False

    def _parse_with_beautifulsoup(self, html: str, topic_id=None) -> Optional[int]:
        if topic_id is None:
            return None
        topic_id = str(topic_id)
        soup = BeautifulSoup(html, 'html.parser')
        values = []
        for scope in soup.find_all(lambda tag: self._tag_topic_id(tag) == topic_id):
            for tag in [scope] + scope.find_all(True):
                if not self._belongs_to_topic(tag, scope, topic_id):
                    continue
                for attribute in self.VIEW_ATTRIBUTES:
                    if tag.has_attr(attribute):
                        values.append(self._parse_display_count(tag[attribute]))
                if self.VIEW_CLASSES.intersection(tag.get('class', [])):
                    # Текст вложенного видео или другого топика не относится к этому счётчику.
                    own_text = ' '.join(
                        text.strip() for text in tag.find_all(string=True)
                        if text.strip() and self._belongs_to_topic(text.parent, scope, topic_id)
                    )
                    for text in (
                        tag.get('title'), tag.get('aria-label'), tag.get('data-count'), own_text,
                    ):
                        values.append(self._parse_display_count(text))
        return self._consistent_count(values)

    def _find_views_in_structure(self, data, topic_id=None) -> Optional[int]:
        if topic_id is None:
            return None
        values = []
        topic_id = str(topic_id)
        topic_keys = ('topic_id', 'topicId', 'media_topic_id')
        skip_keys = {'videos', 'video', 'photos', 'photo', 'comments', 'users', 'groups'}

        def visit(value, is_topic=False):
            if isinstance(value, dict):
                types = value.get('@type', value.get('type', []))
                if not isinstance(types, list):
                    types = [types]
                if any(
                    isinstance(kind, str) and kind.rsplit('/', 1)[-1].lower() in (
                        'video', 'movie', 'photo', 'user', 'group', 'videoobject', 'imageobject',
                    )
                    for kind in types
                ):
                    return
                identities = [str(value[key]) for key in topic_keys if key in value]
                if is_topic and 'id' in value:
                    identities.append(str(value['id']))
                if identities and all(identity == topic_id for identity in identities):
                    for key in ('views_count', 'view_count', 'viewCount', 'views'):
                        values.append(parse_count(value.get(key)))
                for key, child in value.items():
                    if key not in skip_keys:
                        visit(child, key in ('media_topics', 'media_topic', 'topics', 'topic'))
            elif isinstance(value, list):
                for child in value:
                    visit(child, is_topic)

        visit(data)
        return self._consistent_count(values)

    def _parse_javascript_data(self, html: str, topic_id=None) -> Optional[int]:
        soup = BeautifulSoup(html, 'html.parser')
        decoder = json.JSONDecoder()
        values = []
        for script in soup.find_all('script'):
            text = script.get_text().strip()
            candidates = []
            if script.get('type') in ('application/json', 'application/ld+json'):
                candidates.append(text)
            for match in re.finditer(
                r'(?:window\.(?:__INITIAL_STATE__|__data)|(?:var|let|const)\s+data)\s*=\s*', text
            ):
                candidates.append(text[match.end():].lstrip())
            for candidate in candidates:
                try:
                    data, _ = decoder.raw_decode(candidate)
                    values.append(self._find_views_in_structure(data, topic_id))
                except (ValueError, RecursionError):
                    continue
        return self._consistent_count(values)

    def _read_html_views(self, url, topic_id) -> Optional[int]:
        response = self._request('get', url)
        if response is None:
            return None
        html = response.text
        if self.config.get('debug_mode') in (True, 'debug'):
            filename = f'ok_debug_{time.time_ns()}.html'
            try:
                Path(filename).write_text(html, encoding='utf-8')
            except OSError:
                print('Не удалось сохранить отладочную HTML-страницу.')
        return self._consistent_count((
            self._parse_with_beautifulsoup(html, topic_id),
            self._parse_javascript_data(html, topic_id),
        ))

    def _get_views_via_advanced_parsing(self, ok_post: Dict) -> Optional[int]:
        return self._read_html_views(ok_post.get('url', ok_post['original_link']), ok_post['topic_id'])

    def _get_views_via_mobile_version(self, ok_post: Dict) -> Optional[int]:
        url = parse_url(ok_post.get('url', ok_post['original_link']))
        if url.hostname == 'm.ok.ru':
            return None
        mobile_url = urllib.parse.urlunsplit(('https', 'm.ok.ru', url.path, '', ''))
        return self._read_html_views(mobile_url, ok_post['topic_id'])


def build_results(posts_data, detailed_results, unrecognized_links=None):
    total = sum(item['views'] or 0 for item in detailed_results)
    unavailable = sum(item['views'] is None for item in detailed_results)
    summary = {}
    for platform, posts in posts_data.items():
        rows = [item for item in detailed_results if item['platform'] == platform]
        summary[platform] = len(posts)
        summary[f'{platform}_views'] = sum(item['views'] or 0 for item in rows)
        summary[f'{platform}_unavailable'] = sum(item['views'] is None for item in rows)
    unrecognized = list(unrecognized_links or [])
    return {
        'total_views': total,
        'formatted_total': f'{total / 1000:.1f}'.replace('.', ','),
        'timestamp': datetime.now().isoformat(timespec='seconds'),
        'complete': (
            not unavailable and not unrecognized
            and len(detailed_results) == sum(len(posts) for posts in posts_data.values())
        ),
        'unavailable_count': unavailable,
        'unrecognized_links': unrecognized,
        'platform_summary': summary,
        'detailed_results': detailed_results,
    }


def save_results(results):
    filename = f"results_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    write_json_atomic(filename, results)
    write_json_atomic('results.json', results)
    return filename


def main():
    print('=' * 50)
    print('ПАРСЕР ПРОСМОТРОВ ДЛЯ VK, TELEGRAM И OK.RU')
    print('Версия 2.1 — проверяемые счётчики и явные ошибки')
    print('=' * 50)
    try:
        config = ConfigManager(DEFAULT_CONFIG)
        config.print_config_summary()
        social_parser = SocialMediaParser(config)
        links = social_parser.read_links_from_file()
        if not links:
            print('Нет ссылок для обработки.')
            return 1 if social_parser.link_read_failed else 0
        posts_data = social_parser.extract_post_ids(links)
        details = []
        # Создаём и настраиваем только те клиенты, для которых есть ссылки.
        for platform, parser_class in (('vk', VKParser), ('telegram', TelegramParser), ('ok', OKParser)):
            posts = posts_data[platform]
            if not posts:
                continue
            print(f'\nОБРАБОТКА {platform.upper()}: {len(posts)} постов')
            instance = parser_class(config)
            try:
                _, rows = instance.get_views(posts)
                details.extend(rows)
            finally:
                if platform in ('vk', 'ok'):
                    instance.session.close()
        results = build_results(posts_data, details, social_parser.unrecognized_links)
        # Сохраняем и нулевой, и частичный результат — старый отчёт не выдаётся за новый.
        filename = save_results(results)
        print(f"\nПолучено просмотров: {results['total_views']:,} ({results['formatted_total']} тыс.)")
        if not results['complete']:
            print(
                f"Результат неполный. Без счётчика: {results['unavailable_count']}; "
                f"нераспознанных ссылок: {len(results['unrecognized_links'])}."
            )
        print(f'Сохранены results.json и {filename}')
        return 0 if results['complete'] else 1
    except (ConfigError, OSError, EOFError) as error:
        message = str(error) if isinstance(error, ConfigError) else type(error).__name__
        print(f'Не удалось завершить обработку: {message}')
        return 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('\nПрервано пользователем.')
        sys.exit(130)
