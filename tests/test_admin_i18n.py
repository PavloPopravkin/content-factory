"""Admin page catalogs: parity, no literal text in templates, a word for every stored code, the tenant's language."""
import ast
from enum import StrEnum
from html.parser import HTMLParser
import importlib.util
from pathlib import Path
import re
import shutil
from string import Formatter
import sys

from fastapi.testclient import TestClient
import pytest

from adminkit import Clock, SECRET, login, seed
from content_factory import models, shabbat
from content_factory.admin import i18n
from content_factory.admin.app import PLATFORM_SCREENS, TENANT_SCREENS, create_app
from content_factory.admin.auth import AuthSettings
from content_factory.bot.i18n import I18nError, LANGUAGES, check_parity
from content_factory.config import load_tenant
from content_factory.storage import Store, Via

ROOT = Path(__file__).parents[1]
SOURCE = ROOT / 'src/content_factory'
ADMIN = SOURCE / 'admin'
PAGES = sorted((ADMIN / 'pages').glob('*.html'))
PERSON_ATTRIBUTES = ('title', 'aria-label', 'alt', 'placeholder', 'data-label')
HTML = {'accept': 'text/html'}
LETTER = re.compile(r'[^\W\d_]')
PHRASES = i18n.PHRASES
SQL = re.compile(r'\b(SELECT|INSERT|UPDATE|DELETE|AND|ORDER BY)\b')


def forms(entry):
    return list(entry.values()) if isinstance(entry, dict) else [entry]


def strings(node):
    return {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def trees(directory):
    return [ast.parse(path.read_text(encoding='utf-8')) for path in sorted(directory.rglob('*.py'))]


def called(node):
    return getattr(node.func, 'attr', getattr(node.func, 'id', None))


class Visible(HTMLParser):
    """What a person sees or hears: text nodes and the attributes that carry text."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.lang, self.texts = None, []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'html':
            self.lang = values.get('lang')
        self.texts += [values[name].strip() for name in PERSON_ATTRIBUTES if values.get(name)]

    def handle_data(self, data):
        if data.strip():
            self.texts.append(' '.join(data.split()))


# Catalogs

def test_the_three_catalogs_have_the_same_keys_and_parameters():
    i18n.validate_catalogs()
    broken = {language: dict(i18n.catalog(language)) for language in LANGUAGES}
    del broken['ru']['plan.today']
    with pytest.raises(I18nError, match='plan.today'):
        check_parity(broken)


@pytest.mark.parametrize('language', LANGUAGES)
def test_texts_are_plain_and_in_their_own_alphabet(language):
    foreign = {'uk': '[ыэёъ]', 'ru': '[іїєґ]', 'en': '[Ѐ-ӿ]'}[language]
    for key, entry in i18n.catalog(language).items():
        for text in forms(entry):
            assert re.fullmatch(r'[\x20-\x7eЀ-ӿ·ʼ]+', text), key
            assert not re.search('[<>&]', text), key
            assert not re.search(foreign, text, re.IGNORECASE), key


def test_a_broken_catalog_stops_the_start(tmp_path, monkeypatch):
    def broken():
        raise I18nError('broken')

    monkeypatch.setattr(i18n, 'validate_catalogs', broken)
    with pytest.raises(I18nError):
        create_app(tmp_path / 'admin.sqlite3', AuthSettings(jwt_secret=SECRET.encode()))


def test_every_key_in_use_exists_and_every_key_is_used():
    known = set(i18n.catalog('en'))
    templates = '\n'.join(path.read_text(encoding='utf-8') for path in PAGES)
    literal = set(re.findall(r"\bt\('([a-z0-9_.]+)'", templates))
    groups = set(re.findall(r"\bword\('([a-z_]+)'", templates))
    constants = set()
    for tree in trees(ADMIN):
        constants |= strings(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
                continue
            if called(node) in {'t', 'text'}:
                literal.add(node.args[1].value)
            elif called(node) == 'word':
                groups.add(node.args[1].value)
    # views.health_view names its keys without the section.
    literal |= {f'health.{node.args[0].value}' for tree in trees(ADMIN) for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'text'
                and node.args and isinstance(node.args[0], ast.Constant)}
    assert literal <= known, sorted(literal - known)
    assert all(any(key.startswith(f'code.{group}.') for key in known) for group in groups), groups
    dynamic = ('date.weekday.', 'date.month.', 'media.', *(f'{section}.' for section in PHRASES),
               *(f'code.{group}.' for group in groups))
    unused = {key for key in known - literal - constants if not key.startswith(dynamic)}
    assert not unused, sorted(unused)


# Templates and scripts

@pytest.mark.parametrize('path', PAGES, ids=lambda path: path.name)
def test_a_template_has_no_text_of_its_own(path):
    source = re.sub(r'\{#.*?#\}', '', path.read_text(encoding='utf-8'), flags=re.DOTALL)
    # A literal inside an expression is a text too: {{ 'Yes' if ... }}, {{ "none" if ... }}, {{ n ~ ' error' }}.
    source = re.sub(r'data-value="[^"]*"', '', source)  # read by scripts/approve_via_admin.py, not by a person
    literals = [a or b for tag in re.findall(r'\{\{.*?\}\}|\{%.*?%\}', source, flags=re.DOTALL)
                for a, b in re.findall(r"'([^']*)'|\"([^\"]*)\"", tag)]
    assert not [text for text in literals if re.search(r'^[A-Z][a-z]|[A-Za-z] | [A-Za-z]', text)]
    assert not re.findall(r"""\{\{-?\s*['"][A-Za-z]""", source)
    html = re.sub(r'\{%.*?%\}|\{\{.*?\}\}', '', source, flags=re.DOTALL)
    assert not [text for text in Visible(html).texts if LETTER.search(text)]


@pytest.mark.parametrize('name', ['views.py', 'screens.py'])
def test_a_screen_has_no_text_of_its_own(name):
    tree = ast.parse((ADMIN / name).read_text(encoding='utf-8'))
    skipped = set()  # documentation, exceptions and the log: a refusal is translated by its phrase, the log is ours
    for node in ast.walk(tree):
        if (isinstance(node, ast.Raise) or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                or isinstance(node, ast.Call) and called(node) in {'warning', 'exception', 'error', 'info'}):
            skipped |= {id(inner) for inner in ast.walk(node)}
    own = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)
           and id(node) not in skipped and re.search(r'[A-Za-z]{2,} [A-Za-z]{2,}', node.value) and not SQL.search(node.value)}
    known = {text for entry in i18n.catalog('en').values() for text in forms(entry)}
    assert own - known <= {'YourHelp autopost'}  # the name of the old pipeline


def test_the_script_takes_its_texts_from_the_page():
    script = (ADMIN / 'static/admin.js').read_text(encoding='utf-8')
    base = (ADMIN / 'pages/base.html').read_text(encoding='utf-8')
    names = re.findall(r'\bshow\("([^"]+)"', script)
    assert names and all(name.startswith('data-') and f'{name}="' in base for name in names)
    assert script.count('textContent') == 1


# Stored codes

def codes():
    enums: dict[str, type[StrEnum]] = {
        'role': models.Role, 'state': models.State, 'kind': models.Kind, 'tenant_kind': models.TenantKind,
        'approval_mode': models.ApprovalMode, 'bot_mode': models.BotMode, 'owner': models.ActivePublisher,
        'origin': models.AssetOrigin, 'step': models.AttemptStep, 'attempt': models.AttemptState, 'via': Via}
    for group, enum in enums.items():
        yield from ((group, code.value) for code in enum)
    yield from (('shabbat', code.value) for code in shabbat.Code)
    yield from (('screen', name) for name in (*TENANT_SCREENS, *PLATFORM_SCREENS, 'error'))
    yield from (('verdict', name) for name in ('allow', 'deny'))
    yield from (('language', name) for name in LANGUAGES)
    for tree in trees(SOURCE):
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and called(node) in {'event', '_event'} and len(node.args) > 1
                    and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)):
                yield 'event', node.args[1].value
    for name in ('admission.py', 'guard_journal.py'):
        for node in ast.walk(ast.parse((SOURCE / name).read_text(encoding='utf-8'))):
            if (isinstance(node, ast.Call) and called(node) == 'append' and getattr(node.func.value, 'id', '') == 'reasons'
                    and isinstance(node.args[0], ast.Constant)):
                yield 'reason', node.args[0].value


@pytest.mark.parametrize('language', LANGUAGES)
def test_every_stored_code_has_a_word(language):
    found = set(codes())
    assert {('event', 'slot_approved'), ('reason', 'slot_changed')} <= found
    missing = {(group, code) for group, code in found if f'code.{group}.{code}' not in i18n.catalog(language)}
    assert not missing, sorted(missing)


@pytest.mark.parametrize('language', LANGUAGES)
def test_an_unknown_code_is_shown_as_it_is(language):
    assert i18n.word(language, 'state', 'brand_new') == 'brand_new'
    assert i18n.reason(language, 'brand_new:detail') == 'brand_new:detail'
    assert i18n.phrase(language, 'http', 'something else') == 'something else'
    assert 'tz Mars' in i18n.shabbat_reason(language, 'unknown tz Mars')


def test_recognised_texts_are_still_the_texts_of_the_core():
    said = set().union(*(strings(tree) for tree in trees(SOURCE)))
    for key, entry in i18n.catalog('en').items():
        # The blackout texts are composed from the rule type, so their whole form is in no single literal.
        if key.startswith(tuple(f'{section}.' for section in PHRASES)) and not key.startswith('plan_rule.blackout_'):
            for literal, *_ in Formatter().parse(entry):
                assert not literal.strip() or any(literal.strip() in text for text in said), key


def test_a_reason_keeps_its_detail_in_every_language():
    assert i18n.reason('en', 'policy:slot missed') == 'policy:slot missed'
    for language in ('uk', 'ru'):
        shown = i18n.reason(language, 'policy:unknown channel my-channel')
        assert 'my-channel' in shown and 'unknown' not in shown and 'policy' not in shown


@pytest.mark.parametrize('language, words', [
    ('en', {1: '1 video', 2: '2 videos', 5: '5 videos'}),
    ('uk', {1: '1 файл', 2: '2 файли', 5: '5 файлів', 11: '11 файлів', 21: '21 файл'}),
    ('ru', {1: '1 файл', 2: '2 файла', 5: '5 файлов', 11: '11 файлов', 21: '21 файл'})])
def test_counts_follow_the_plural_rules(language, words):
    key = 'media.video' if language == 'en' else 'media.total'
    assert {n: i18n.t(language, key, n=n) for n in words} == words


# Pages

@pytest.fixture(scope='module')
def seeded(tmp_path_factory):
    config = load_tenant(ROOT / 'examples/tenants/demo/tenant.yaml')
    config.schedule.blackout = []
    config.schedule.min_gap_minutes = 0
    directory = tmp_path_factory.mktemp('admin-i18n')
    return directory / 'admin.sqlite3', seed(directory / 'admin.sqlite3', config)


@pytest.fixture
def world(tmp_path, seeded):
    source, ids = seeded
    path, clock = tmp_path / 'admin.sqlite3', Clock()
    shutil.copy2(source, path)
    # The admin of the demo tenant is a platform administrator too: the platform screens then have a tenant session.
    settings = AuthSettings(jwt_secret=SECRET.encode(), cookie_secure=False, platform_admins=frozenset({'demo-admin'}))
    return create_app(path, settings, clock=clock), path, clock, ids


def speak(path, **languages):
    with Store(path) as store, store.db:
        for slug, language in languages.items():
            store.db.execute("UPDATE tenant SET config=json_set(config,'$.languages.ops',?) WHERE tenant_slug=?", (language, slug))


def addresses(ids):
    """Every screen, under a user who may open it."""
    admin = ([f'/cf/{name}' for name, roles in TENANT_SCREENS.items() if models.Role.ADMIN in roles]
             + [f'/cf/{name}' for name in PLATFORM_SCREENS]
             + [f'/cf/plan/{ids[f"demo-{state}"]}' for state in ('awaiting', 'approved', 'delivered', 'shabbat', 'imported')]
             + ['/cf/plan?week=2026-11-09', '/cf/library?view=history', '/cf/journal?tab=unknown', '/cf/journal?tab=guard',
                '/cf/journal?tab=events'])
    return {'demo-admin': admin, 'demo-approver': ['/cf/approvals', f'/cf/approvals/{ids["demo-awaiting"]}']}


def visible_pages(http, clock, ids):
    for user, own in addresses(ids).items():
        login(http, clock, user)
        for address in own:
            response = http.get(address)
            assert response.status_code == 200, address
            yield address, Visible(response.text)


def english_only(language):
    """English texts that a page in `language` must not show, as they are and capitalised."""
    own = {text for entry in i18n.catalog(language).values() for text in forms(entry)}
    english = {text for entry in i18n.catalog('en').values() for text in forms(entry) if '{' not in text}
    english |= {text.capitalize() for text in english}
    # 'ok' is what the seed stores as an unknown guard reason, so it is shown raw.
    return {text for text in english - own - {text.capitalize() for text in own} if LETTER.search(text)} - {'ok'}


@pytest.mark.parametrize('language', ['uk', 'ru'])
def test_every_screen_speaks_the_language_of_the_tenant(world, language):
    app, path, clock, ids = world
    speak(path, demo=language)
    banned = english_only(language)
    sentences = {text for text in banned if text.count(' ') >= 2}
    with TestClient(app, raise_server_exceptions=False) as http:
        for address, page in visible_pages(http, clock, ids):
            assert page.lang == language, address
            assert i18n.word(language, 'screen', 'plan') in page.texts, address
            assert not banned & set(page.texts), (address, banned & set(page.texts))
            whole = ' '.join(page.texts)
            assert not [text for text in sentences if text in whole], address


@pytest.mark.parametrize('language', ['pl', '', 'en-GB'])
def test_a_language_without_a_catalog_gets_english(world, language):
    app, path, clock, ids = world
    speak(path, demo=language)
    with TestClient(app, raise_server_exceptions=False) as http:
        for address, page in visible_pages(http, clock, ids):
            assert page.lang == 'en' and 'Plan' in page.texts, address
            assert not re.search('[Ѐ-ӿ]', ' '.join(page.texts)), address


def test_errors_speak_the_session_and_english_without_one(world):
    app, path, clock, ids = world
    speak(path, demo='uk')
    with TestClient(app, raise_server_exceptions=False) as http:
        page = Visible(http.get('/cf/plan', headers=HTML).text)
        assert page.lang == 'en' and i18n.t('en', 'error.open_from_postiz') in page.texts
        login(http, clock, 'demo-contributor')
        response = http.get('/cf/policy', headers=HTML)
        page = Visible(response.text)
        assert response.status_code == 403 and page.lang == 'uk' and i18n.t('uk', 'http.role') in page.texts
        headers = login(http, clock, 'demo-approver')
        response = http.post(f'/cf/approvals/{ids["demo-awaiting"]}/approve', data={'x': '1'}, headers=headers)
        assert response.status_code == 409
        assert i18n.t('uk', 'approve.form_invalid') in ' '.join(Visible(response.text).texts)


def test_two_tenants_of_one_process_do_not_mix(world):
    app, path, clock, _ = world
    speak(path, demo='uk', other='ru')
    with (TestClient(app, raise_server_exceptions=False) as first, TestClient(app, raise_server_exceptions=False) as second):
        login(first, clock)
        login(second, clock, 'other-admin', 'org-b')
        for _ in range(2):
            for http, language in ((first, 'uk'), (second, 'ru')):
                page = Visible(http.get('/cf/plan').text)
                assert page.lang == language and i18n.t(language, 'plan.today') in page.texts


@pytest.mark.parametrize('language', LANGUAGES)
def test_a_caption_is_escaped_and_never_read_as_a_template(world, language):
    app, path, clock, ids = world
    caption = 'Post for {name} <b>bold</b>'
    speak(path, demo=language)
    with Store(path) as store:
        slot = store.get_slot('demo', ids['demo-awaiting'])
        store.revise('demo', slot.id, caption=caption, at=slot.at)
    with TestClient(app, raise_server_exceptions=False) as http:
        login(http, clock)
        for address in ('/cf/plan', f'/cf/plan/{slot.id}'):
            html = http.get(address).text
            assert 'Post for {name} &lt;b&gt;bold&lt;/b&gt;' in html and '<b>bold' not in html, address
            assert caption in Visible(html).texts, address


@pytest.mark.parametrize('language', LANGUAGES)
def test_the_approval_script_reads_a_page_in_any_language(world, language, monkeypatch):
    spec = importlib.util.spec_from_file_location('approve_via_admin_i18n', ROOT / 'scripts/approve_via_admin.py')
    script = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, script)  # dataclasses look their module up
    spec.loader.exec_module(script)
    app, path, clock, ids = world
    speak(path, demo=language)
    with TestClient(app, raise_server_exceptions=False) as http:
        login(http, clock)
        page = script.Page(http.get(f'/cf/plan/{ids["demo-approved"]}').text)
    assert page.slot_id == ids['demo-approved']
    assert [(row['history-via'], row['history-current']) for row in page.history] == [('cli', 'yes')]
    assert script.HASH.fullmatch(page.history[0]['history-hash'])
