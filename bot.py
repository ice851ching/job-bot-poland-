import os
import asyncio
import logging
import re
import time
import hashlib
import html
import json
import hmac
import urllib.parse
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv
from supabase import create_client, Client
from aiohttp import web, ClientSession
from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove,
    WebAppInfo, BufferedInputFile, LabeledPrice, PreCheckoutQuery
)
from aiogram.filters import Command, CommandObject
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
GITHUB_TRIGGER_TOKEN = os.getenv("GITHUB_TRIGGER_TOKEN")
GITHUB_OWNER = os.getenv("GITHUB_OWNER")
GITHUB_REPO = os.getenv("GITHUB_REPO")
GITHUB_WORKFLOW_FILE = os.getenv("GITHUB_WORKFLOW_FILE", "scraper.yml")
GITHUB_REF = os.getenv("GITHUB_REF", "main")

# Твой ID администратора
ADMIN_ID = 6526189823

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

# Локальные блокировки для каждого пользователя, чтобы исключить Race Condition при отправке
USER_LOCKS = {}

def get_user_lock(tid: int) -> asyncio.Lock:
    if tid not in USER_LOCKS:
        USER_LOCKS[tid] = asyncio.Lock()
    return USER_LOCKS[tid]

DONATE_ACCOUNT = "84 9511 0000 0052 9681 3000 0010"

# ==================== VIP ====================
VIP_PRICE_STARS = 100          # цена в Telegram Stars
VIP_PRICE_PLN = 8              # ориентировочная цена в злотых (для отображения рядом со звёздами)
VIP_DURATION_DAYS = 60         # срок VIP за одну покупку
VIP_PAYLOAD = "vip_60d"        # идентификатор товара в инвойсе

# Источники, которые получают только VIP-пользователи (у бесплатных: OLX, Praca.pl, RocketJobs, Lento)
# Ключи VIP-источников: сравниваются НЕ по точному совпадению, а по префиксу нормализованного
# названия (регистр, пробелы, точки, "(beta)" и т.п. игнорируются): "GoWork", "Gowork.pl", "GoWork (beta)" -> "gowork"
VIP_ONLY_SOURCES = {"gowork", "infopraca"}

def is_vip_source(source) -> bool:
    """True, если вакансия из источника, доступного только VIP (GoWork / Infopraca)."""
    key = re.sub(r"[^a-z0-9]", "", str(source or "").lower())
    return any(key.startswith(v) for v in VIP_ONLY_SOURCES)

# Слать ли VIP-источники в каналы-сателлиты. False = каналы получают только бесплатные 4 сайта.
CHANNELS_ALLOW_VIP_SOURCES = False

BLOCKED_KEYWORDS = [
    "uber", "bolt", "glovo", "uber eats", "bolt food",
    "wolt", "dostawca jedzenia", "kurier rowerowy",
    "kierowca uber", "kierowca bolt", "kierowca glovo",
]

# Стоп-слова для «не нашей» аудитории (белые воротнички, врачи, IT, переводчики).
# Сравнение идёт по заголовку, без регистра и БЕЗ польских диакритик (ł -> l, ą -> a и т.д.),
# так что писать можно в любом виде. Слова — основы: "lekarz" ловит "lekarza", "lekarz dentysta" и т.д.
STOP_WORDS = [
    # --- ВРАЧИ, ИНЖЕНЕРЫ, ЮРИСТЫ, ТОП-МЕНЕДЖМЕНТ ---
    "lekarz", "lekarka", "stomatolog", "dentysta", "chirurg", "pediatra",
    "kardiolog", "neurolog", "psychiatra", "farmaceuta", "farmaceutka", 
    "weterynarz", "ordynator", "fizjoterapeuta", "fizjoterapeutka",
    "inżynier", "architekt", "kierownik budowy", "geodeta", "projektant",
    "kierownik", "kierowniczka", "dyrektor", "manager", "head of",
    "prawnik", "adwokat", "radca prawny", "główny księgowy", "główna księgowa",
    "biegły rewident", "doradca podatkowy", "notariusz",
    "spawacz", "tokarz", "operator cnc", "operator dźwigu", 
    "kwalifikowany pracownik ochrony", "szef regionu", "szefowa regionu",

    # --- КОМАНДИРОВКИ, ГЕРМАНИЯ И РАБОТА ЗА РУБЕЖОМ ---
    "niemcy", "holandia", "belgia", "norwegia", "szwecja", "francja", 
    "zagranica", "delegacje", "delegacja", "wyjazd do", "niemczech", "hydraulik", "programista", "informatyk", "księgowa",
    "praca za granicą", "księgowy/a", "fakturzyst", "lektromonter", "sieci elektroenergetycznych", "zarządzania flotą", "księgowy", "księgowego",
    "irlandia", "farmacji", "przedstawiciel handlowy", "przedstawicielka handlowa", "stralsund",
    # (Новые дополнения по странам и командировкам):
    "do niemiec", "z niemiec", "niemieckiej", "niemiecki", "niemieckiego", "niemieckich", "w holandii", "do holandii", "z holandii", "holenderskiej",

    # --- СЛОЖНЫЙ IT, RAZRABOTKA, ERP, AI, СИСАДМИНЫ И АНАЛИТИКА ---
    "trader", "commodity", "e-commerce", "geospatial", "data technician",
    "synoptyk", "meteorologik", "wprowadzania danych", "asystent biura",
    "asystentka biura", "administracyjno-biurowy", "księgowość",
    "systemów erp", "web developer", "wordpress", "planowania i analiz",
    "analityk danych", "analityk biznesowy", "raportowania i analiz",
    "analizy danych", "analiza danych", "administrator systemów", "administratorka systemów",
    "sysadmin", "web", "developer", "chemicznej", "ds. ai",
    # (Новые дополнения по IT/платформам):
    "platformami integracyjnymi", "integracyjnymi", "elektromobilności",

    # --- ЛИЦЕНЗИРУЕМАЯ МЕДИЦИНА, ФАРМА И ЛАБОРАТОРИИ ---
    "onkologocznego", "dilo", "pielęgniarka", "pielęgniarz",
    "rejestratorka medyczna", "rejestrator medyczny", "sterylizacji medycznej", 
    "bioetycznej", "diagnosta laboratoryjny",
    "przedstawiciel medyczny", "farmaceutycznej", "neofilologii", "Detektyw", "Międzynarodowej", "Terapeuta",
    "przedstawicielka medyczna", "medical sales", "pharma",
    "sprzedaż farmaceutyczna", "pielęgniarkę", "Fizjoterapeutów", "niemieckojęzycznego", "międzynarodowym",
    # (Новые дополнения по фарме):
    "przedstawiciel medyczno-farmaceutyczny", "przedstawicielka medyczno-farmaceutyczna", "medyczno-farmaceutyczny",

    # --- СТРАХОВАНИЕ, OZE, ФРАНШИЗЫ, ХОЛОДНЫЙ B2B ТЕЛЕМАРКЕТИНГ ---
    "promotor", "liderów sprzedaży", "lider sprzedaży", "ludzi sprzedaży",
    "opiekun klienta b2b", "projekty inwestycyjne", "projektów inwestycyjnych",
    "pozyskiwania klientów", "telemarketing b2b",
    "ubezpieczeń", "reklama kancelarii", "franczyzobiorca", "franczyzobiorczyni",
    "doradca energetyczny", "oze", "doradca techniczno-handlowy",
    # (Новые дополнения по менеджменту продаж):
    "menedżer zespołu sprzedaży", "menedżerka zespołu sprzedaży", "menedżer", "menedżerka", "menadżer",

    # --- СПЕЦ-ОХРАНА И ЛИЦЕНЗИИ (SUFO) ---
    "sufo", "grupa interwencyjna", "licencja pracownika ochrony",

    # --- УЗКИЕ ПРЕПОДАВАТЕЛИ (Школа/Репетиторы режутся) ---
    "nauczyciel", "nauczycielka", "przedszkola", "anatomii", "sprzedaży farmaceutycznej",

    # --- СПЕЦТЕХНИКА, ПОГРУЗЧИКИ UTB, ВОДИТЕЛИ C/E/МЕЖДУНАРОДКА, МЕХАНИКА ---
    "c+e", "kat. c+e", "kat c+e", "cementowóz", "kierowca międzynarodowy", 
    "kierowca kat. c", "kierowca c", "kierowca e", "autotransporter",
    "szambiark", "operator koparki", "koparki", "operator utb", "utb",
    "wywrotkę", "wywrotka", "silników okrętowych",
    "trasa międzynarodowa", "trasach międzynarodowych", "skoczek",
    # (Новые дополнения по правам C/CE и спецтехнике):
    "kat. c", "kat c", "kat ce", "kat. ce", "powyżej 3,5", "powyzej 3,5", "powyższej 3,5", "3,5 t", "3,5t", "3.5t", "ładowacz",

    # --- УЗКАЯ ПРОМЫШЛЕННОСТЬ, ТЕХНОЛОГИ, СВАРКА TIG 141, СТРОЙНАДЗОР ---
    "cieśla", "zbrojarz", "murarz", "kominiarz", "serwisant", "klimatyzacji",
    "nadzoru budowlanego", "inspektor jakości", "kosztorysant", "rurociągów",
    "spawanie 141", "141",
    # (Новые дополнения по кровельщикам, конструкторам и механикам):
    "dekarz", "dekarzy", "dekarze", "konstruktor", "konstruktorka", "elektromechanik", "elektromechaniczka",

    # --- ОФИС, СПЕДИЦИЯ, УПРАВЛЕНИЕ, БАНКИ, HR, ПСИХОЛОГИЯ ---
    "spedytor", "spedytorka",
    "biznesu edukacyjnego",
    "regionalny menedżer", "regionalna menedżerka", "psycholog",
    "konsultant medyczny", "mechanik samochodowy", "autobusy",
    "zwojenie silników", "stacja prób", "psychoterapeuta", "psychoterapeutka",
    "serwisant pv", "bankier", "logopedę", "logopeda", "utrzymanie ruchu",
    "mechatronik", "doradca biznesowy", "blacharz", "asystent projektów",
    "compliance", "talent acquisition", "rekrutacja opiekunek",
    "elektryk przemysłowy", "działu personalnego",
    # (Новые дополнения по автопарку):
    "obsługi floty", "obslugi floty", "obsługa floty",

    # --- ЭНЕРГЕТИКА, МАРКЕТИНГ (B2B/Performance), ГОССЛУЖБА ---
    "energetyk", "energetyczka", "okablowanie rozdzielnic", "performance marketingu",
    "handlowiec b2b", "koparko-ładowarki", "koparko-ładowarka", "administracyjno-finansowych",
    "przedstawiciel bankowy", "sprzedaży aut z usa", "leasingu",
    "sprzedaży zagranicznej", "koordynacja pracy biura", "koordynacji pracy biura",
    "inspektor", "inspektorka", "budżetowych", "księgowo-rachunkowym",
    "ds. inwestycji", "wczesnoszkolna", "szkole podstawowej", "wdrożeniowiec",
    "brygadzista", "urządzeń dźwigowych", "technik rtg", "cbct",

    # --- РИЕЛТОРЫ, IT-DATA, КИБЕРБЕЗОПАСНОСТЬ, ХИМИЯ/ЭКОЛОГИЯ, НАЛОГИ ---
    "agent nieruchomości", "agentka nieruchomości", "rozwoju danych", "automatyzacji",
    "recyklingu", "przetwarzania odpadów", "reach i clp", "cyberbezpieczeństwa",
    "analiz finansowych", "diagnosta samochodowy", "skp", "vat specialist",

    # --- ТОЧНЫЙ ВЫСОКИЙ ГРЕЙД (С ТАРШИЕ / ГЛАВНЫЕ ДОЛЖНОСТИ) ---
    "starszy specjalista", "starsza specjalistka", "główny", "główna", "senior", "lead",

    "BEZ CV", "Medyczny", "Danish", "Serbian", "Danii", "hydraulicznych",
    "DevOps", "Public Relations", "Informatycznego", "Specjalista Podatków", "Programmer", "Czech",
    "Romanian", "elektroenergetyczna", "Geolog", "Analityk", "MIĘDZYNARODOWĘ", "BEZ CV|",
    "Szwajcarii", "Szwajcaria", "Laboratoryjnej", "Склад", "Складу", "Elektrotechnika", "Backoffice", "Analyst", "fizjoterapeuty",
    "współpracy", "Protetyk", "obsługi budynku", "Norwegii", "Międzynarodowy", "ochrony środowiska", "HISZPAŃSKI", "hiszpański",
    "Controllingu Finansowego", "Międzynarodowych", "Kolejowego", "Elektroradiolog", "naukowe", "Wodno-kanalizacyjnych", "Komunikacji",
    "PR", "Medical", "Ekspert", "Doktoranckich", "Budowlano-Technicznym", "Fizjologii", "radiokomunikacyjnych", "Administrative",
    "hydraulicznych", "suwnica", "suwnicy", "konstrukcji stalowych", "PaPM",
    "SAP", "Lotniczego", "Francji", "Grafik DTP", "складах", "виробництво", "виробництві", "egzekucji", "Egzekucji", "certyfikacji",

    # --- УЗКИЕ ЯЗЫКОВЫЕ ПРЕПОДАВАТЕЛИ (Английский разрешён!) ---
    "niemieckiego", "francuskiego", "hiszpańskiego", "włoskiego", 
    "norweskiego", "duńskiego", "szwedzkiego", "Farmakologia", "Farmakologii",
    "Medyczna", "German", "zdalnej", "Digital", "Księgowej", "Okulisty", "Księgowej",
    "Dentystycznych", "Dietycznego", "księgowej", "Technolog", "dentystyczny", "Kadr i Płac",
    "kadr i płac", "matematyki", "Ambassador", "Farmaceutyczna", "Farmaceutyczny", "prawnego", "holenderskiego"
    # --- ПСИХОТЕРАПИЯ И ЗАВИСИМОСТИ ---
    "psychoterapeutę", "psychoterapeuta", "psychoterapeutki", "psychoterapeutka",
    "psychoterapeutów", "uzależnień", "terapeuta uzależnień", "terapeutę uzależnień", 
    "kpof", "kpof-a", "monitoring wizyjny", "monitoringu wizyjnego", "kat C", "kat. C",
    "kat.C", "Pyszne.pl",  "maszynisty", "maszynista", "świadectwo maszynisty", "forwarder", "forwardera",
    "rehabilitant", "rehabilitanta", "przygotowaniem pedagog", "serwisu urządzeń",
    "pozwoleniem na broń", "pozwolenie na broń", "zastępca brygadzisty",
    "procesów biznesowych", "nieruchomości handlowych", "pozwoleń wodnoprawnych",
    "zarządzie zlewni", "hydrotechnicznego", "stopniu wodnym", "grupy kontrolnej",
    "geotechnical", "geotechnik", "engineer", "berlin", "berlina", "do berlina",
    "członek zarządu", "zarządu ds.",
    "elektro-mechanika", "elektryka", "elektronik", "BERLINIE", "włoskim", "telekomunikacyjnych",
    "nieruchomości", "Ambasador", "Ambasadorka", "Ambasador/Ambasadorka", "francuskim", "B2B",
    "Maszyn Budowlanych", "Reumatolog", "Oprogramowania", "Oprogramowanie", "Lider", "Liderka", 
    "Zdalna", "Zdalnie", "Telekomunikacyjne", "Mechanik", "wentylacji", "Fizioterapeuta", "Elektryk", "Elektryczka",
    "Geodezji", "Prawnych", "Prawnych", "Cybersecurity",
    "cybersecurity", "Staż", "Stażysta", "Pedagog", "Szwajcarii", "Zagranicznego",
    "Medycznej", "Zdalny", "Niderlandzkim", "Kategoria D", "Fizyk", "Laboratorium", "Rachunkowości", "Klinicznych", "Spanish", "Hungarian"
]

# Короткие слова, которые нельзя искать как подстроку (иначе "it" совпадёт с половиной заголовков).
# Здесь совпадение только по ЦЕЛОМУ слову: "Specjalista IT" -> блок, "Magazynier Bielsko" -> ок.
STOP_WORDS_EXACT = ["it", "qa"]

_PL_FOLD = str.maketrans("ąćęłńóśźż", "acelnoszz")


def _fold(text: str) -> str:
    return (text or "").lower().translate(_PL_FOLD)


_BLOCKED_SUBSTRINGS = tuple(dict.fromkeys(_fold(w) for w in BLOCKED_KEYWORDS + STOP_WORDS))
_BLOCKED_WORDS_RE = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(_fold(w)) for w in STOP_WORDS_EXACT) + r")(?!\w)"
)

# Подписи кнопок нижнего меню локализованы через TEXTS (ключи btn_reset/btn_stop/btn_help/btn_restart/btn_cv)

# Шаблоны резюме, доступные только VIP-пользователям (совпадает с data-tpl в index.html)
VIP_ONLY_CV_TEMPLATES = {"t4", "t5", "t6"}

# Временный лимит-трекер резюме (в памяти: user_id -> список timestamp генераций за последние 24 часа)
CV_LIMIT_TRACKER = {}

# ==================== LEAD CAPTURE (анкета "Zostaw zgłoszenie" под вакансиями) ====================
# Форма (lead_form.html) хостится отдельно (Netlify), открывается через Mini App ссылку
# https://t.me/<бот>/<app_short_name>?startapp=job_<id> — это ОБЫЧНАЯ url-кнопка, а не WebAppInfo,
# потому что inline-кнопки типа web_app работают только в личных чатах с ботом и не проходят
# в постах в каналах-сателлитах. Ссылка на Mini App работает откуда угодно и всё равно открывает
# форму как полноценный WebApp с подписанным initData — telegram_id получаем внутри веб-эппа.
LEAD_APP_SHORT_NAME = os.getenv("LEAD_APP_SHORT_NAME", "")  # short_name Mini App, заданный в @BotFather (/newapp)
LEAD_BUTTON_TEXT = "Nie pasuje? Dobierzemy inną pracę"
LEAD_EVERY_N = 5  # кнопка анкеты только под каждой N-й вакансией в чате (1 = под каждой)
_lead_sent_counter: dict = {}  # chat_id -> сколько карточек уже отправлено (в памяти, сбрасывается при рестарте)
LEAD_EVERY_N_OVERRIDE = {-1001716517416: 1}  # Познань: кнопка анкеты под КАЖДОЙ карточкой (остальные чаты — LEAD_EVERY_N)
LEAD_LIMIT_PER_DAY = 3  # максимум заявок с одного telegram_id в сутки
LEAD_STATUS_VALUES = {"pl_ue", "karta_pobytu", "wiza", "ochrona_czasowa"}  # синхронизировано с <select id="status"> в lead_form.html

# Username бота, нужен для сборки ссылки на Mini App. Заполняется один раз при старте (см. main()).
BOT_USERNAME = None


class SetupStates(StatesGroup):
    lang = State()
    city = State()
    etat = State()
    umowa = State()


# Состояния для админки
class AdminStates(StatesGroup):
    waiting_for_ad = State()
    confirm_ad = State()


# Фиксированный список городов (порядок = по количеству украинцев). Свой город вписать нельзя —
# в БД и в запросы к сайтам попадают только значения из этого whitelist.
# (отображаемое название, ASCII-ключ для callback_data)
CITIES = [
    ("Warszawa", "warszawa"), ("Wrocław", "wroclaw"),
    ("Kraków", "krakow"), ("Poznań", "poznan"),
    ("Gdańsk", "gdansk"), ("Łódź", "lodz"),
    ("Szczecin", "szczecin"), ("Katowice", "katowice"),
    ("Gdynia", "gdynia"), ("Bydgoszcz", "bydgoszcz"),
    ("Lublin", "lublin"), ("Rzeszów", "rzeszow"),
    ("Gorzów Wielkopolski", "gorzow"), ("Białystok", "bialystok"),
    ("Zielona Góra", "zielona-gora"), ("Toruń", "torun"),
    ("Częstochowa", "czestochowa"), ("Opole", "opole"),
    ("Gliwice", "gliwice"), ("Sosnowiec", "sosnowiec"),
    ("Radom", "radom"), ("Kielce", "kielce"),
    ("Bielsko-Biała", "bielsko-biala"), ("Olsztyn", "olsztyn"),
    ("Legnica", "legnica"), ("Rybnik", "rybnik"),
]
CITY_BY_KEY = {key: name for name, key in CITIES}

CITY_SLUGS = {
    "warszawa": "warszawa", "kraków": "krakow", "krakow": "krakow",
    "wrocław": "wroclaw", "wroclaw": "wroclaw",
    "poznań": "poznan", "poznan": "poznan",
    "gdańsk": "gdansk", "gdansk": "gdansk",
    "łódź": "lodz", "lodz": "lodz",
    "katowice": "katowice", "lublin": "lublin",
    "toruń": "torun", "torun": "torun",
    "szczecin": "szczecin", "bydgoszcz": "bydgoszcz",
    "białystok": "bialystok", "bialystok": "bialystok",
    "gdynia": "gdynia",
    "częstochowa": "czestochowa", "czestochowa": "czestochowa",
    "sosnowiec": "sosnowiec",
    "rzeszów": "rzeszow", "rzeszow": "rzeszow",
    "kielce": "kielce", "gliwice": "gliwice",
    "zabrze": "zabrze", "olsztyn": "olsztyn", "opole": "opole",
    "zielona góra": "zielona-gora", "zielona gora": "zielona-gora",
    "radom": "radom",
    "gorzów wielkopolski": "gorzow-wielkopolski", "gorzow wielkopolski": "gorzow-wielkopolski",
    "gorzów": "gorzow-wielkopolski", "gorzow": "gorzow-wielkopolski",
    "bielsko-biała": "bielsko-biala", "bielsko-biala": "bielsko-biala",
    "legnica": "legnica", "rybnik": "rybnik",
}

# ==================== КАРТА КАНАЛОВ ДЛЯ АВТОПОСТИНГА ====================
CHANNELS_MAPPING = {
    "Lublin": {"tag": "Praca_Lublin", "id": -1004402210524, "limit": 7},                          # @Praca_Lublin
    "Białystok": {"tag": "Praca_Belostok", "id": -1004359303051, "limit": 7},                       # @Praca_Belostok
    "Radom": {"tag": "Praca_Radom", "id": -1003797919409, "limit": 7},                           # @Praca_Radom
    "Częstochowa": {"tag": "Praca_Czestochowa", "id": -1004372087006, "limit": 7},                     # @Praca_Czestochowa
    "Rzeszów": {"tag": "Praca_rzeszow_ua", "id": -1003849575739, "limit": 7},                         # @Praca_rzeszow_ua
    "Gdańsk": {"tag": "Rabota_Gdansk_ua", "id": -1004432735605, "limit": 9},                          # @Rabota_Gdansk_ua
    "Kraków": {"tag": "PracaKrakow", "id": -1003956905015, "limit": 9},                          # @PracaKrakow
    "Szczecin": {"tag": "Praca_Szczecin", "id": -1003953428416, "limit": 7},                        # @Praca_Szczecin
    "Gliwice": {"tag": "rabota_gliwice", "id": -1003332626026, "limit": 7},                        # @rabota_gliwice
    "Katowice": {"tag": "Katowice_rabota", "id": -1004380046261, "limit": 7},                          # @Katowice_rabota
    "Opole": {"tag": "Praca_Opole", "id": -1004412087784, "limit": 7},                          # @Praca_Opole
    "Łódź": {"tag": "LodzRobota", "id": -1004493875798, "limit": 7},                          # @LodzRobota
    "Wrocław": {"tag": "rabota_WroclawUA", "id": -1004475099126, "limit": 7},                          # @rabota_WroclawUA
    "Toruń": {"tag": "robota_Torun", "id": -1004446519984, "limit": 7},                          # @robota_Torun
    "Zielona Góra": {"tag": "robota_zielona_gora", "id": -1003953807151, "limit": 7},                          # @robota_zielona_gora
    "Bydgoszcz": {"tag": "robota_bydgoszcz", "id": -1004457394908, "limit": 7},                          # @robota_bydgoszcz
    "Poznań": {"tag": "Poznan_Rabota", "id": -1003909884722, "limit": 7},                          # @Poznan_Rabota
    # Познань (по просьбе админа): до 8 вакансий за пост, не чаще раза в 2.5 ч,
    # только с 09:00 до 21:00 по Варшаве, без звука
    "Poznań (ветка)": {"city": "Poznań", "id": -1001716517416, "limit": 8, "thread_id": 81854,
               "interval_hours": 2.5, "silent": True,
               "active_hours": (9, 21)},                                                          # Ветка познань (кнопка анкеты: под каждой карточкой, см. LEAD_EVERY_N_OVERRIDE)
    "Bydgoszcz (ua)": {"id": -1001759834702, "limit": 5, "thread_id": 1427, "lead_button": False,
                       "city": "Bydgoszcz"}    # Ветка 1445 в Быдгощ @ua_bydgoszcz (ключ уникальный, город — в "city")
}

UMOWY = [
    ("Dowolna", "any"),
    ("Umowa o pracę", "umowa_o_prace"),
    ("Umowa zlecenie", "umowa_zlecenie"),
    ("Umowa o dzieło", "umowa_o_dzielo"),
    ("B2B", "b2b"),
    ("Staż / Praktyки", "staz"),
]

UMOWY_DISPLAY = {
    "umowa_o_prace": "Umowa o pracę",
    "umowa_zlecenie": "Umowa zlecenie",
    "umowa_o_dzielo": "Umowa o dzieło",
    "b2b": "B2B",
    "staz": "Staż / Практики",
}

ETAT_DISPLAY = {
    "full": "Pełny etat",
    "part": "Niepełny etat",
}

TEXTS = {
    "ru": {
        "welcome": (
            "👋 Привет! Я помогу найти работу в Польше.\n\n"
            "Буду присылать свежие вакансии по мере их появления "
            "с OLX, Praca.pl, RocketJobs и Lento.pl.\n\n"
            "Выбери язык:"
        ),
        "choose_city": "🏙 Выбери город:",
        "choose_etat": "⏰ Выбери тип занятости (можно несколько):\n\nНажми нужные, потом ✅ Готово",
        "choose_umowa": "📋 Выбери тип договора:",
        "saved": (
            "✅ Фильтры сохранены!\n\n"
            "🏙 Город: {city}\n"
            "⏰ Занятость: {etat}\n"
            "📋 Договор: {umowa}\n\n"
            "🔍 Ищу свежие вакансии на OLX, Praca.pl, Rocket Jobs и Lento.pl..."
        ),
        "loading_city": (
            "🔍 По этому городу собираю свежие вакансии...\n"
            "Подожди 30–60 секунд."
        ),
        "no_jobs": "😔 Пока нет вакансий по твоим фильтрам.\nБуду проверять каждые 15 минут!",
        "menu_active": "🟢 Бот запущен и ищет вакансии. Кнопки управления ниже 👇",
        "stop_donate": (
            "⏹ Рассылка остановлена.\n\n"
            "🙏 Надеюсь, с моей помощью тебе удалось найти желанную вакансию.\n"
            "Ты получил то, что хотел — а если хочешь отблагодарить "
            "дедди лавэхой, то реализуй и это своё желание 😏\n\n"
            f"💳 <code>{DONATE_ACCOUNT}</code>\n\n"
            "По вопросам и сотрудничеству: @Hriaker1"
        ),
        "reset_msg": "🔄 Фильтры сброшены! Начнём заново.\n\nВыбери язык:",
        "help": (
            "🤖 <b>Что умеет бот:</b>\n\n"
            "Агрегирует публично доступные вакансии "
            "с OLX, Praca.pl, RocketJobs и Lento.pl и присылает их тебе.\n\n"
            "<b>Управление:</b>\n"
            "<b>🔄 Сбросить фильтры</b> — настроить фильтры заново\n"
            "<b>⏹ Остановить</b> — остановить рассылку\n"
            "<b>ℹ️ Помощь/VIP</b> — эта справка\n"
            "<b>/vip</b> — ⭐ VIP-версия: 6 сайтов вместо 4, поиск без остановок и стильные шаблоны резюме\n"
            "<b>#⃣ Создать резюме</b> — конструктор резюме с моментальным получением PDF в чат (лимит: 3 резюме в день)\n\n"
            "По вопросам и сотрудничеству: @Hriaker1"
        ),
        "already_stopped": "ℹ️ Ты не подписан на вакансии. Нажми кнопку ниже чтобы начать.",
        "btn_all": "🇵🇱 Вся Польша",
        "btn_done": "✅ Готово",
        "after_initial": (
            "👆 Это были последние актуальные вакансии за сегодня.\n\n"
            "🔄 Теперь бот будет присылать только новые вакансии "
            "по мере их появления на OLX, Praca.pl, RocketJobs и Lento.pl."
        ),
        "search_paused": (
            "⏸ <b>Поиск временно приостановлен</b>\n\n"
            "Ты пользуешься поиском уже 3 дня. Чтобы бот продолжил присылать "
            "тебе свежие вакансии бесплатно, подтверди, что ты всё ещё ищешь работу! 👇"
        ),
        "btn_continue": "🔄 Продолжить поиск",
        "search_renewed": "🟢 Отлично! Поиск успешно возобновлен еще на 3 дня. Свежие вакансии уже в пути! 🚀",
        "vip_promo": (
            "⭐ <b>Хочешь больше вакансий?</b>\n\n"
            "С <b>VIP</b> бот ищет на <b>6 сайтах вместо 4</b> — добавляются "
            "<b>GoWork.pl</b> (beta) и <b>Infopraca.pl</b>, а поиск работает "
            "<b>без остановок каждые 3 дня</b>. А ещё — <b>стильные VIP-шаблоны резюме</b>.\n\n"
            "💰 <b>{price} ⭐ (≈{price_pln} zł) = {days} дней VIP</b>\n\n"
            "👇 Подробнее — кнопка ниже или команда /vip"
        ),
        "vip_info": (
            "⭐ <b>VIP-версия</b>\n\n"
            "<b>Что даёт VIP:</b>\n"
            "• <b>+2 сайта в поиске</b> — всего 6 вместо 4:\n"
            "   🔹 <b>GoWork.pl (beta)</b> — элитные вакансии и проверенные работодатели. "
            "Источник №1 в Польше по объёму прямых предложений от фирм. "
            "В VIP-ленте ты получаешь вакансии с GoWork мгновенно — откликайся раньше 90% других кандидатов, "
            "пока объявление не утонуло в спаме.\n"
            "   🔹 <b>Infopraca.pl</b> — доступ к надёжным польским фирмам. "
            "Площадка, где работодатели платят за размещение вакансий, а значит — ищут сотрудников всерьёз. "
            "В VIP-подписке ты не пропустишь ни одного официального оффера с InfoPraca.\n"
            "• <b>Поиск без остановок</b> — в бесплатном плане поиск нужно подтверждать каждые 3 дня, "
            "в VIP этого нет.\n"
            "• <b>Стильные шаблоны резюме</b> — в конструкторе резюме (#⃣) открываются эксклюзивные VIP-шаблоны с более современным дизайном.\n\n"
            "<b>Сравнение:</b>\n"
            "🆓 Бесплатно: OLX, Praca.pl, RocketJobs, Lento.pl + подтверждение каждые 3 дня + базовые шаблоны резюме\n"
            "⭐ VIP: OLX, Praca.pl, RocketJobs, Lento.pl + GoWork.pl (beta) + Infopraca.pl, без остановок + стильные шаблоны резюме\n\n"
            "💰 <b>Цена: {price} ⭐ (≈{price_pln} zł) Telegram Stars за {days} дней VIP.</b>\n"
            "Разовый платёж, автопродления нет."
        ),
        "vip_active_line": "✅ <b>VIP активен до {until}.</b>\nЕсли продлишь сейчас, новые {days} дней добавятся к текущему сроку.\n\n",
        "btn_buy_vip": "⭐ Купить VIP — {price} ⭐ (≈{price_pln} zł) / {days} дней",
        "btn_extend_vip": "⭐ Продлить на {days} дней — {price} ⭐ (≈{price_pln} zł)",
        "btn_vip_details": "ℹ️ Подробнее про VIP",
        "vip_invoice_title": "VIP на {days} дней",
        "vip_invoice_desc": "6 сайтов вместо 4 (+ GoWork.pl и Infopraca.pl) и поиск без остановок каждые 3 дня + стильные шаблоны резюме. Срок действия — {days} дней.",
        "vip_invoice_label": "VIP {days} дней",
        "vip_thanks": (
            "🎉 <b>Оплата прошла — VIP активирован!</b>\n\n"
            "VIP действует до <b>{until}</b>.\n"
            "Теперь бот ищет на 6 сайтах (добавились GoWork.pl и Infopraca.pl) "
            "и не останавливается каждые 3 дня. Также тебе открылись стильные VIP-шаблоны резюме. Спасибо за поддержку! ⭐"
        ),
        "vip_pay_error": "⚠️ Оплата прошла, но при активации VIP возникла ошибка. Напиши @Hriaker1 — всё быстро исправим.",
        "paysupport": "💬 По вопросам оплаты пиши: @Hriaker1\nУкажи свой Telegram ID и время платежа.",
        "btn_cv": "#⃣ Создать резюме",
        "btn_reset": "🔄 Сбросить фильтры",
        "btn_stop": "⏹ Остановить",
        "btn_help": "ℹ️ Помощь/VIP",
        "btn_restart": "🚀 Запустить заново",
    },
    "pl": {
        "welcome": (
            "👋 Cześć! Pomogę znaleźć pracę w Polsce.\n\n"
            "Będę wysyłać nowe oferty na bieżąco z OLX, Praca.pl, RocketJobs i Lento.pl.\n\n"
            "Wybierz język:"
        ),
        "choose_city": "🏙 Wybierz miasto:",
        "choose_etat": "⏰ Wybierz etat (można kilka):\n\nPotem ✅ Gotowe",
        "choose_umowa": "📋 Wybierz umowę:",
        "saved": (
            "✅ Zapisane!\n\n"
            "🏙 Miasto: {city}\n"
            "⏰ Etat: {etat}\n"
            "📋 Umowa: {umowa}\n\n"
            "🔍 Szukam ofert na OLX, Praca.pl, RocketJobs i Lento.pl..."
        ),
        "loading_city": "🔍 Szukam nowych ofert dla tego miasta...\nPoczekaj 30–60 секунд.",
        "no_jobs": "😔 Brak ofert. Sprawdzam co 15 min!",
        "menu_active": "🟢 Bot działa i szuka ofert. Przyciski poniżej 👇",
        "stop_donate": (
            "⏹ Wysyłka zatrzymana.\n\n"
            f"💳 <code>{DONATE_ACCOUNT}</code>\n\n"
            "Pytania i współpraca: @Hriaker1"
        ),
        "reset_msg": "🔄 Zresetowano! Zaczynamy od nowа.\n\nWybierz język:",
        "help": (
            "🤖 <b>Co robi bot:</b>\n\n"
            "Agreguje oferty pracy z OLX, Praca.pl, RocketJobs i Lento.pl.\n\n"
            "<b>🔄 Ustaw od nowa</b> — ustaw filtry od nowa\n"
            "<b>⏹ Zatrzymaj</b> — zatrzymaj wysyłkę\n"
            "<b>ℹ️ Pomoc/VIP</b> — ta pomoc\n"
            "<b>/vip</b> — ⭐ wersja VIP: 6 serwisów zamiast 4, wyszukiwanie bez przerw i stylowe szablony CV\n"
            "<b>#⃣ Stwórz CV</b> — kreator CV z bezpośrednim przesłaniem PDF (limit: 3 na dobę)\n\n"
            "Pytania i współpraca: @Hriaker1"
        ),
        "already_stopped": "ℹ️ Nie masz subskrypcji. Naciśnij przycisk poniżej.",
        "btn_all": "🇵🇱 Cała Polska",
        "btn_done": "✅ Gotowe",
        "after_initial": (
            "👆 To były ostatnie aktualne oferty z dzisiaj.\n\n"
            "🔄 Bot będzie teraz wysyłać tylko nowe oferty na bieżąco."
        ),
        "search_paused": (
            "⏸ <b>Wyszukiwanie wstrzymane</b>\n\n"
            "Korzystasz z bota już od 3 dni. Aby kontynuować darmowe otrzymywanie "
            "nowych ofert, potwierdź, że nadal szukasz pracy! 👇"
        ),
        "btn_continue": "🔄 Kontynuuj wyszukiwanie",
        "search_renewed": "🟢 Super! Wyszukiwanie zostało wznowione na kolejne 3 dni. Nowe oferty już wkrótce! 🚀",
        "vip_promo": (
            "⭐ <b>Chcesz więcej ofert?</b>\n\n"
            "Z <b>VIP</b> bot szuka na <b>6 serwisach zamiast 4</b> — dochodzą "
            "<b>GoWork.pl</b> (beta) i <b>Infopraca.pl</b>, a wyszukiwanie działa "
            "<b>bez przerw co 3 dni</b>. Do tego — <b>stylowe szablony CV VIP</b>.\n\n"
            "💰 <b>{price} ⭐ (≈{price_pln} zł) = {days} dni VIP</b>\n\n"
            "👇 Szczegóły — przycisk poniżej lub komenda /vip"
        ),
        "vip_info": (
            "⭐ <b>Wersja VIP</b>\n\n"
            "<b>Co daje VIP:</b>\n"
            "• <b>+2 serwisy w wyszukiwaniu</b> — razem 6 zamiast 4:\n"
            "   🔹 <b>GoWork.pl (beta)</b> — elitarne oferty i sprawdzeni pracodawcy. "
            "Źródło nr 1 w Polsce pod względem liczby ofert bezpośrednio od firm. "
            "W feedzie VIP dostajesz oferty z GoWork natychmiast — aplikuj szybciej niż 90% innych kandydatów, "
            "zanim ogłoszenie utonie w spamie.\n"
            "   🔹 <b>Infopraca.pl</b> — dostęp do wiarygodnych polskich firm. "
            "Platforma, na której pracodawcy płacą za publikację ofert, a więc szukają pracowników na serio. "
            "W subskrypcji VIP nie przegapisz żadnej oficjalnej oferty z InfoPraca.\n"
            "• <b>Wyszukiwanie bez przerw</b> — w wersji darmowej trzeba co 3 dni potwierdzać "
            "wyszukiwanie, w VIP nie.\n"
            "• <b>Stylowe szablony CV</b> — w kreatorze CV (#⃣) odblokowują się ekskluzywne szablony VIP o nowocześniejszym designie.\n\n"
            "<b>Porównanie:</b>\n"
            "🆓 Darmowa: OLX, Praca.pl, RocketJobs, Lento.pl + potwierdzenie co 3 dni + podstawowe szablony CV\n"
            "⭐ VIP: OLX, Praca.pl, RocketJobs, Lento.pl + GoWork.pl (beta) + Infopraca.pl, bez przerw + stylowe szablony CV\n\n"
            "💰 <b>Cena: {price} ⭐ (≈{price_pln} zł) Telegram Stars za {days} dni VIP.</b>\n"
            "Płatność jednorazowa, bez automatycznego odnawiania."
        ),
        "vip_active_line": "✅ <b>VIP aktywny do {until}.</b>\nJeśli przedłużysz teraz, kolejne {days} dni zostanie dodane do obecnego terminu.\n\n",
        "btn_buy_vip": "⭐ Kup VIP — {price} ⭐ (≈{price_pln} zł) / {days} dni",
        "btn_extend_vip": "⭐ Przedłuż o {days} dni — {price} ⭐ (≈{price_pln} zł)",
        "btn_vip_details": "ℹ️ Więcej o VIP",
        "vip_invoice_title": "VIP na {days} dni",
        "vip_invoice_desc": "6 serwisów zamiast 4 (+ GoWork.pl i Infopraca.pl) i wyszukiwanie bez przerw co 3 dni + stylowe szablony CV. Okres ważności — {days} dni.",
        "vip_invoice_label": "VIP {days} dni",
        "vip_thanks": (
            "🎉 <b>Płatność przyjęta — VIP aktywowany!</b>\n\n"
            "VIP działa do <b>{until}</b>.\n"
            "Bot szuka teraz na 6 serwisach (doszły GoWork.pl i Infopraca.pl) "
            "i nie zatrzymuje się co 3 dni. Odblokowały się też stylowe szablony CV VIP. Dziękuję za wsparcie! ⭐"
        ),
        "vip_pay_error": "⚠️ Płatność przeszła, ale wystąpił błąd przy aktywacji VIP. Napisz do @Hriaker1 — szybko to naprawimy.",
        "paysupport": "💬 W sprawie płatności pisz: @Hriaker1\nPodaj swoje Telegram ID i czas płatności.",
        "btn_cv": "#⃣ Stwórz CV",
        "btn_reset": "🔄 Ustaw od nowa",
        "btn_stop": "⏹ Zatrzymaj",
        "btn_help": "ℹ️ Pomoc/VIP",
        "btn_restart": "🚀 Uruchom ponownie",
    },
    "ua": {
        "welcome": (
            "👋 Привіт! Допоможу знайти роботу в Польщі.\n\n"
            "Бот надсилатиме нові вакансії з OLX, Praca.pl, RocketJobs та Lento.pl.\n\n"
            "Обери мову:"
        ),
        "choose_city": "🏙 Обери місто:",
        "choose_etat": "⏰ Обери зайнятість (можна кілька):\n\nПотім ✅ Готово",
        "choose_umowa": "📋 Обери договір:",
        "saved": (
            "✅ Збережено!\n\n"
            "🏙 Місто: {city}\n"
            "⏰ Зайнятість: {etat}\n"
            "📋 Договір: {umowa}\n\n"
            "🔍 Шукаю вакансії на OLX, Praca.pl, RocketJobs та Lento.pl..."
        ),
        "loading_city": "🔍 Шукаю свіжі вакансії для этого міста...\nЗачекай 30–60 секунд.",
        "no_jobs": "😔 Немає вакансій. Перевірю через 15 хв!",
        "menu_active": "🟢 Бот запущено і шукає вакансії. Кнопки керування нижче 👇",
        "stop_donate": (
            "⏹ Розсилку зупинено.\n\n"
            f"💳 <code>{DONATE_ACCOUNT}</code>\n\n"
            "Питання та співпраця: @Hriaker1"
        ),
        "reset_msg": "🔄 Скинуто! Починаємо заново.\n\nОбери мову:",
        "help": (
            "🤖 <b>Що вміє бот:</b>\n\n"
            "Агрегує публічні вакансії з OLX, Praca.pl, RocketJobs та Lento.pl.\n\n"
            "<b>🔄 Скинути фільтри</b> — налаштувати фільтри заново\n"
            "<b>⏹ Зупинити</b> — зупинити розсилку\n"
            "<b>ℹ️ Допомога/VIP</b> — ця довідка\n"
            "<b>/vip</b> — ⭐ VIP-версія: 6 сайтів замість 4, пошук без зупинок і стильні шаблони резюме\n"
            "<b>#⃣ Створити резюме</b> — конструктор резюме з миттєвим отриманням PDF в чаті (ліміт: 3 на день)\n\n"
            "Питання та співпраця: @Hriaker1"
        ),
        "already_stopped": "ℹ️ Ти не підписаний. Натисни кнопку нижче.",
        "btn_all": "🇵🇱 Вся Польша",
        "btn_done": "✅ Готово",
        "after_initial": (
            "👆 Це були останні актуальні вакансії за сьогодні.\n\n"
            "🔄 Тепер бот надсилатиме лише нові вакансії щойно они з'являться."
        ),
        "search_paused": (
            "⏸ <b>Пошук тимчасово призупинено</b>\n\n"
            "Ти користуєшся пошуком вже 3 дні. Щоб бот продовжував надсилати "
            "тобі свежие вакансії безкоштовно, підтвердь, що ти досі шукаєш роботу! 👇"
        ),
        "btn_continue": "🔄 Продовжити пошук",
        "search_renewed": "🟢 Чудово! Пошук успішно відновлено ще на 3 дні. Свіжі вакансії вже летять до тебе! 🚀",
        "vip_promo": (
            "⭐ <b>Хочеш більше вакансій?</b>\n\n"
            "З <b>VIP</b> бот шукає на <b>6 сайтах замість 4</b> — додаються "
            "<b>GoWork.pl</b> (beta) та <b>Infopraca.pl</b>, а пошук працює "
            "<b>без зупинок кожні 3 дні</b>. А ще — <b>стильні VIP-шаблони резюме</b>.\n\n"
            "💰 <b>{price} ⭐ (≈{price_pln} zł) = {days} днів VIP</b>\n\n"
            "👇 Докладніше — кнопка нижче або команда /vip"
        ),
        "vip_info": (
            "⭐ <b>VIP-версія</b>\n\n"
            "<b>Що дає VIP:</b>\n"
            "• <b>+2 сайти в пошуку</b> — разом 6 замість 4:\n"
            "   🔹 <b>GoWork.pl (beta)</b> — елітні вакансії та перевірені роботодавці. "
            "Джерело №1 у Польщі за обсягом прямих пропозицій від фірм. "
            "У VIP-стрічці ти отримуєш вакансії з GoWork миттєво — відгукуйся раніше за 90% інших кандидатів, "
            "поки оголошення не потонуло в спамі.\n"
            "   🔹 <b>Infopraca.pl</b> — доступ до надійних польських фірм. "
            "Майданчик, де роботодавці платять за розміщення вакансій, а отже — шукають працівників серйозно. "
            "У VIP-підписці ти не пропустиш жодної офіційної пропозиції з InfoPraca.\n"
            "• <b>Пошук без зупинок</b> — у безкоштовному плані пошук треба підтверджувати кожні 3 дні, "
            "у VIP цього немає.\n"
            "• <b>Стильні шаблони резюме</b> — у конструкторі резюме (#⃣) відкриваються ексклюзивні VIP-шаблони з сучаснішим дизайном.\n\n"
            "<b>Порівняння:</b>\n"
            "🆓 Безкоштовно: OLX, Praca.pl, RocketJobs, Lento.pl + підтвердження кожні 3 дні + базові шаблони резюме\n"
            "⭐ VIP: OLX, Praca.pl, RocketJobs, Lento.pl + GoWork.pl (beta) + Infopraca.pl, без зупинок + стильні шаблони резюме\n\n"
            "💰 <b>Ціна: {price} ⭐ (≈{price_pln} zł) Telegram Stars за {days} днів VIP.</b>\n"
            "Разовий платіж, без автопродовження."
        ),
        "vip_active_line": "✅ <b>VIP активний до {until}.</b>\nЯкщо продовжиш зараз, нові {days} днів додадуться до поточного терміну.\n\n",
        "btn_buy_vip": "⭐ Купити VIP — {price} ⭐ (≈{price_pln} zł) / {days} днів",
        "btn_extend_vip": "⭐ Продовжити на {days} днів — {price} ⭐ (≈{price_pln} zł)",
        "btn_vip_details": "ℹ️ Докладніше про VIP",
        "vip_invoice_title": "VIP на {days} днів",
        "vip_invoice_desc": "6 сайтів замість 4 (+ GoWork.pl та Infopraca.pl) і пошук без зупинок кожні 3 дні + стильні шаблони резюме. Термін дії — {days} днів.",
        "vip_invoice_label": "VIP {days} днів",
        "vip_thanks": (
            "🎉 <b>Оплата пройшла — VIP активовано!</b>\n\n"
            "VIP діє до <b>{until}</b>.\n"
            "Тепер бот шукає на 6 сайтах (додалися GoWork.pl та Infopraca.pl) "
            "і не зупиняється кожні 3 дні. Також тобі відкрилися стильні VIP-шаблони резюме. Дякую за підтримку! ⭐"
        ),
        "vip_pay_error": "⚠️ Оплата пройшла, але під час активації VIP сталася помилка. Напиши @Hriaker1 — швидко все виправимо.",
        "paysupport": "💬 З питань оплати пиши: @Hriaker1\nВкажи свій Telegram ID і час платежу.",
        "btn_cv": "#⃣ Створити резюме",
        "btn_reset": "🔄 Скинути фільтри",
        "btn_stop": "⏹ Зупинити",
        "btn_help": "ℹ️ Допомога/VIP",
        "btn_restart": "🚀 Запустити знову",
    },
}


ALL_BTN_RESET = {TEXTS[l]["btn_reset"] for l in TEXTS}
ALL_BTN_STOP = {TEXTS[l]["btn_stop"] for l in TEXTS}
ALL_BTN_HELP = {TEXTS[l]["btn_help"] for l in TEXTS}
ALL_BTN_RESTART = {TEXTS[l]["btn_restart"] for l in TEXTS}
ALL_MENU_BTNS = ALL_BTN_RESET | ALL_BTN_STOP | ALL_BTN_HELP | ALL_BTN_RESTART


def t(lang, key, **kwargs):
    text = TEXTS.get(lang, TEXTS["ru"]).get(key, "")
    return text.format(**kwargs) if kwargs else text


def vip_t(lang, key, **kwargs):
    """t() для VIP-текстов: сама подставляет цену и срок."""
    kwargs.setdefault("price", VIP_PRICE_STARS)
    kwargs.setdefault("price_pln", VIP_PRICE_PLN)
    kwargs.setdefault("days", VIP_DURATION_DAYS)
    kwargs.setdefault("until", "")
    return t(lang, key, **kwargs)


def format_vip_date(dt):
    try:
        return dt.astimezone(ZoneInfo("Europe/Warsaw")).strftime("%d.%m.%Y")
    except Exception:
        return dt.strftime("%d.%m.%Y")


def get_user_lang(tid):
    user = db_get_user(tid)
    return user.get("language", "ru") if user else "ru"


def get_city_slug(city):
    if not city:
        return ""
    cl = city.lower().strip()
    if cl in CITY_SLUGS:
        return CITY_SLUGS[cl]
    for k, v in {
        'ą': 'a', 'ć': 'c', 'ę': 'e', 'ł': 'l',
        'ń': 'n', 'ó': 'o', 'ś': 's', 'ź': 'z',
        'ż': 'z', ' ': '-'
    }.items():
        cl = cl.replace(k, v)
    return cl


def city_matches(job_city, filter_city):
    if not filter_city or filter_city == "all":
        return True
    if not job_city:
        return False
    fc = get_city_slug(filter_city)
    jc = get_city_slug(job_city)
    return fc == jc or fc in jc or jc in fc


def strip_html(text):
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", "", str(text))
    text = re.sub(r"\.css-[a-z0-9]+\{[^}]*\}", "", text)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    return text.strip()


def get_all_job_umowas(raw_umowa):
    if not raw_umowa:
        return []
    u = str(raw_umowa).lower().strip().replace("_", " ").replace("-", " ")
    found = []
    if "zlecenie" in u or "zlecenia" in u or "uz" in u:
        found.append("umowa_zlecenie")
    if "o pracę" in u or "o prace" in u or "uop" in u or "praca" in u:
        found.append("umowa_o_prace")
    if "b2b" in u or "kontrakt" in u or "business" in u:
        found.append("b2b")
    if "dzieło" in u or "dzielo" in u or "uod" in u:
        found.append("umowa_o_dzielo")
    if "staż" in u or "staz" in u or "praktyk" in u or "praktyki" in u or "internship" in u:
        found.append("staz")
    return found


def normalize_etat(etat):
    if not etat:
        return None
    e = str(etat).lower().strip()
    if any(x in e for x in ["part", "niepełny", "niepelny", "1/2", "3/4", "1/4", "pół etatu", "pol etatu", "dodatkowa"]):
        return "part"
    if any(x in e for x in ["full", "pełny", "pelny", "pełen", "pelen", "cały etat", "caly etat"]):
        return "full"
    return None


# ==================== УМНЫЙ ЛОЯЛЬНЫЙ ФИЛЬТР ====================

def job_matches_filter(job, user_filter):
    uf = user_filter.get("umowa", "any")
    ef = user_filter.get("etat_full", True)
    ep = user_filter.get("etat_part", True)
    
    job_umowas = get_all_job_umowas(job.get("umowa"))
    job_etat = normalize_etat(job.get("etat"))

    if uf != "any":
        if job_umowas and uf not in job_umowas:
            return False
        if not job_umowas and uf in ["b2b", "staz", "umowa_o_dzielo"]:
            return False

    if not (ef and ep):
        if job_etat:
            if ep and not ef and job_etat == "full":
                return False
            if ef and not ep and job_etat == "part":
                return False
        elif ep and not ef:
            return False

    return True


# ==================== B2B / STAŻ — НЕ В КАНАЛЫ КРУПНЫХ ГОРОДОВ ====================
# В каналы этих городов не уходят вакансии, у которых в типе договора есть B2B или Staż/praktyki.
# Слаги — как в get_city_slug(). Bydgoszcz действует и на @robota_bydgoszcz, и на ветку "Bydgoszcz (ua)".
NO_B2B_STAZ_CITY_SLUGS = {"krakow", "lodz", "gdansk", "wroclaw", "szczecin", "katowice", "bydgoszcz"}
CHANNEL_BLOCKED_UMOWY = {"b2b", "staz"}


def is_blocked_umowa_for_channel(job, city) -> bool:
    """True, если город канала в NO_B2B_STAZ_CITY_SLUGS и у вакансии договор B2B или Staż."""
    if get_city_slug(city) not in NO_B2B_STAZ_CITY_SLUGS:
        return False
    return any(u in CHANNEL_BLOCKED_UMOWY for u in get_all_job_umowas(job.get("umowa")))


def is_delivery_job(job):
    """True, если вакансию нельзя слать: курьеры/такси (BLOCKED_KEYWORDS) или стоп-слова (STOP_WORDS)."""
    title = _fold(job.get("title"))
    if any(kw in title for kw in _BLOCKED_SUBSTRINGS):
        return True
    return bool(_BLOCKED_WORDS_RE.search(title))


# ==================== ПРИОРИТИЗАЦИЯ И ЛИМИТ OLX ====================

# Города, где OLX генерит слишком много вакансий: за один цикл (15 мин) шлём максимум N штук с OLX.
# Остальные не теряются: они остаются неотправленными и уходят в следующих циклах (лучшие — первыми).
OLX_CAP_CITIES = {"krakow", "lodz", "wroclaw"}
OLX_CAP_PER_CYCLE = 2

# Пессимизация: вакансии с этими словами в заголовке НЕ блокируются, а уходят в конец очереди.
# Сравнение как у STOP_WORDS: без регистра и без польских диакритик, по подстроке (слова — основы).
DEPRIORITIZE_WORDS = [
    # --- СТРОЙКА И ОТДЕЛКА ---
    "budowlan", "budowa", "budowy", "budowie", "budownict", "na budow",
    "pomocnik budowlan", "pracownik budowlan", "malarz", "malowani", "tynkarz", "tynkowani",
    "gladz", "gipsow", "plyt gipsowo", "glazurnik", "kafelk", "plytkarz", "ukladani",
    "posadzk", "wylewk", "betoniarz", "betonowani", "szalunk", "zbrojen", "rusztowa",
    "ocieplen", "docieplen", "elewac", "fasad", "izolacj", "brukarz", "brukarsk",
    "wykonczeni", "remont", "monter", "montaz", "instalator", "stolarz", "slusarz",
    "ogrodzeni", "dachow", "pokryc dachow", "murowani", "kafelkarz", "ekipa budowlan",
    "stal zbrojeniowa", "konstrukcji stalowych", "konstrukcji drewnianych",
    # --- КУРЬЕРЫ / ДОСТАВКА ---
    "kurier", "roznosiciel", "rozwoz", "dostarczani", "rozwoz", "Elektryk", "Logistyki", "Logistyka", "inwestycyjnych",
    "Medyczna", "Medyczny", "duńskim", "włoskim", "czeskim", "Logistyki", "belgijskim", "Belgii", "Kucharz", "Norwegii"
]
_DEPRIORITIZE_SUBSTRINGS = tuple(dict.fromkeys(_fold(w) for w in DEPRIORITIZE_WORDS))


def is_deprioritized_job(job) -> bool:
    title = _fold(job.get("title"))
    return any(w in title for w in _DEPRIORITIZE_SUBSTRINGS)


def job_priority(job) -> int:
    """
    Чем выше — тем раньше вакансия уйдёт. Плюсы: указана зарплата, указан тип договора,
    неполный рабочий день (+ бонус, если есть всё сразу). Стройка/курьерство — сильный минус.
    """
    score = 0
    has_salary = bool(str(job.get("salary") or "").strip())
    has_umowa = bool(get_all_job_umowas(job.get("umowa")))
    is_part = normalize_etat(job.get("etat")) == "part"
    if has_salary:
        score += 2
    if has_umowa:
        score += 2
    if is_part:
        score += 3
    if has_salary and has_umowa and is_part:
        score += 3
    if is_deprioritized_job(job):
        score -= 20
    return score


def sort_by_priority(jobs):
    """Стабильная сортировка: при равном приоритете сохраняется исходный порядок (свежесть)."""
    return sorted(jobs, key=lambda j: -job_priority(j))


def is_olx_source(source) -> bool:
    return "olx" in re.sub(r"[^a-z0-9]", "", str(source or "").lower())


def olx_cap_for_city(city):
    """Лимит OLX за цикл для города (Краков/Лодзь/Вроцлав) или None, если ограничения нет."""
    return OLX_CAP_PER_CYCLE if get_city_slug(city) in OLX_CAP_CITIES else None


def is_invalid_olx_url(url: str) -> bool:
    if not url:
        return True

    url_lower = url.lower()
    if "olx.pl" in url_lower:
        if "/oferta/" not in url_lower:
            return True
        if "/uzytkownik/" in url_lower:
            return True
        
    return False


def parse_iso_datetime(dt_str: str) -> datetime:
    if not dt_str:
        return datetime.min.replace(tzinfo=timezone.utc)
    dt_str = dt_str.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


# ==================== DATABASE (FAIL-SAFE + FULL RETRY) ====================

def db_upsert_user(tid, username=None):
    try:
        supabase.table("users").upsert(
            {"telegram_id": tid, "username": username, "is_active": True},
            on_conflict="telegram_id"
        ).execute()
    except Exception as e:
        logger.error(f"db_upsert_user: {e}")


def db_get_user(tid):
    try:
        r = supabase.table("users").select("telegram_id, language, is_active").eq("telegram_id", tid).execute()
        return r.data[0] if r.data else None
    except:
        return None


def db_set_user_active(tid, a):
    try:
        supabase.table("users").update({"is_active": a}).eq("telegram_id", tid).execute()
    except:
        pass


def db_upsert_filter(tid, city, ef, ep, umowa):
    try:
        now_str = datetime.now(timezone.utc).isoformat()
        supabase.table("user_filters").upsert(
            {
                "telegram_id": tid,
                "city": city,
                "etat_full": ef,
                "etat_part": ep,
                "umowa": umowa,
                "is_paused": False,
                "last_renewal": now_str
            },
            on_conflict="telegram_id"
        ).execute()
    except Exception as e:
        logger.error(f"db_upsert_filter: {e}")


def db_delete_filter(tid):
    try:
        supabase.table("user_filters").delete().eq("telegram_id", tid).execute()
    except:
        pass


def db_get_filter(tid):
    try:
        r = supabase.table("user_filters").select("telegram_id, city, umowa, etat_full, etat_part, is_paused, last_renewal").eq("telegram_id", tid).execute()
        return r.data[0] if r.data else None
    except:
        return None


def db_get_active_filters():
    try:
        r = supabase.table("user_filters") \
            .select("telegram_id, city, umowa, etat_full, etat_part, is_paused, last_renewal") \
            .eq("is_paused", False).execute()
        return r.data or []
    except:
        return []


def db_get_all_active_users():
    try:
        r = supabase.table("users").select("telegram_id").eq("is_active", True).execute()
        return [row["telegram_id"] for row in r.data] if r.data else []
    except Exception as e:
        logger.error(f"db_get_all_active_users error: {e}")
        return []


def db_get_city_audience():
    """
    Аудитория для таргетированной рассылки: {slug: {"label": str, "ids": [telegram_id, ...]}}.
    Берутся только живые пользователи (telegram_id > 0, is_active=True) с сохранённым фильтром.
    Города группируются по slug ("Wrocław" и "wroclaw" — один город), city='all' -> slug 'all'.
    При ошибке БД возвращает None.
    """
    from collections import Counter
    try:
        active = set(db_get_all_active_users())
        rows, offset, page = [], 0, 1000
        while True:
            r = supabase.table("user_filters").select("telegram_id, city").range(offset, offset + page - 1).execute()
            if not r.data:
                break
            rows.extend(r.data)
            if len(r.data) < page:
                break
            offset += page
    except Exception as e:
        logger.error(f"db_get_city_audience error: {e}")
        return None

    groups = {}
    for row in rows:
        tid = row.get("telegram_id")
        if not tid or tid < 0 or tid not in active:
            continue
        raw = (row.get("city") or "all").strip() or "all"
        slug = get_city_slug(raw)
        g = groups.setdefault(slug, {"ids": set(), "names": Counter()})
        g["ids"].add(tid)
        g["names"][raw] += 1

    return {
        slug: {"label": g["names"].most_common(1)[0][0], "ids": sorted(g["ids"])}
        for slug, g in groups.items()
    }


def db_get_sent_job_ids(tid, job_ids=None) -> set:
    """
    История отправки для tid.
    - job_ids передан: возвращает, какие из них уже отправлялись (быстро и без лимита 1000 строк PostgREST).
    - job_ids не передан: вся история с пагинацией (Supabase молча режет ответ до 1000 строк).
    При ошибке возвращает None (вызывающий код пропускает цикл, чтобы не слать дубли).
    """
    ids = set()
    try:
        if job_ids is not None:
            job_ids = list(job_ids)
            for i in range(0, len(job_ids), 100):
                chunk = job_ids[i:i + 100]
                for attempt in range(3):
                    try:
                        r = (
                            supabase.table("sent_jobs")
                            .select("job_id")
                            .eq("telegram_id", tid)
                            .in_("job_id", chunk)
                            .execute()
                        )
                        ids.update(row["job_id"] for row in (r.data or []))
                        break
                    except Exception:
                        if attempt == 2:
                            raise
                        time.sleep(0.5 * (attempt + 1))
        else:
            offset = 0
            while True:
                for attempt in range(3):
                    try:
                        r = (
                            supabase.table("sent_jobs")
                            .select("job_id")
                            .eq("telegram_id", tid)
                            .order("job_id")
                            .range(offset, offset + 999)
                            .execute()
                        )
                        break
                    except Exception:
                        if attempt == 2:
                            raise
                        time.sleep(0.5 * (attempt + 1))
                rows = r.data or []
                ids.update(row["job_id"] for row in rows)
                if len(rows) < 1000:
                    break
                offset += 1000
        return ids
    except Exception as e:
        logger.error(f"❌ db_get_sent_job_ids failed for {tid} after 3 attempts: {e}")
        return None


def db_mark_sent_batch(tid, job_ids: list) -> bool:
    """Пакетная фиксация отправки напрямую в Supabase"""
    if not job_ids:
        return True
    for attempt in range(3):
        try:
            records = [{"telegram_id": tid, "job_id": jid} for jid in job_ids]
            supabase.table("sent_jobs").upsert(
                records,
                on_conflict="telegram_id,job_id",
                ignore_duplicates=True
            ).execute()
            return True
        except Exception as e:
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            logger.error(f"❌ db_mark_sent_batch error for {tid}: {e}")
            return False
    return False


def db_clear_sent(tid):
    try:
        supabase.table("sent_jobs").delete().eq("telegram_id", tid).execute()
    except:
        pass


def db_renew_search_filter(tid):
    try:
        now_str = datetime.now(timezone.utc).isoformat()
        supabase.table("user_filters").update({
            "is_paused": False,
            "last_renewal": now_str
        }).eq("telegram_id", tid).execute()
        return True
    except Exception as e:
        logger.error(f"db_renew_search_filter: {e}")
        return False


def db_pause_search_filter(tid):
    try:
        now_str = datetime.now(timezone.utc).isoformat()
        supabase.table("user_filters").update({
            "is_paused": True
        }).eq("telegram_id", tid).execute()
        return True
    except Exception as e:
        logger.error(f"db_pause_search_filter: {e}")
        return False


# ==================== VIP (DATABASE) ====================

def db_get_vip_until(tid):
    """Дата окончания VIP (datetime) или None. Отдельный запрос — чтобы не ломать db_get_user."""
    try:
        r = supabase.table("users").select("vip_until").eq("telegram_id", tid).execute()
        if r.data and r.data[0].get("vip_until"):
            return parse_iso_datetime(r.data[0]["vip_until"])
    except Exception as e:
        logger.error(f"db_get_vip_until({tid}): {e}")
    return None


def db_is_vip(tid) -> bool:
    until = db_get_vip_until(tid)
    return bool(until and until > datetime.now(timezone.utc))


def db_get_active_vip_ids():
    """Множество telegram_id с действующим VIP. При ошибке БД возвращает None (а не пустое множество!)."""
    try:
        now_str = datetime.now(timezone.utc).isoformat()
        r = supabase.table("users").select("telegram_id").gt("vip_until", now_str).execute()
        return {row["telegram_id"] for row in r.data} if r.data else set()
    except Exception as e:
        logger.error(f"db_get_active_vip_ids: {e}")
        return None


def db_activate_vip(tid, days):
    """Выдаёт или продлевает VIP. Если VIP ещё действует — новый срок прибавляется к текущему.
    Возвращает новую дату окончания или None, если записать не удалось."""
    for attempt in range(3):
        try:
            r = supabase.table("users").select("vip_until").eq("telegram_id", tid).execute()
            current = None
            if r.data and r.data[0].get("vip_until"):
                current = parse_iso_datetime(r.data[0]["vip_until"])
            now = datetime.now(timezone.utc)
            base = current if (current and current > now) else now
            new_until = base + timedelta(days=days)
            supabase.table("users").upsert(
                {"telegram_id": tid, "vip_until": new_until.isoformat()},
                on_conflict="telegram_id"
            ).execute()
            return new_until
        except Exception as e:
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            logger.error(f"❌ db_activate_vip({tid}) failed: {e}")
    return None


def db_log_vip_payment(tid, charge_id, stars, vip_until):
    """Журнал платежей (нужен charge_id для возвратов). Не критично: если таблицы нет — просто лог."""
    try:
        supabase.table("vip_payments").insert({
            "telegram_id": tid,
            "telegram_charge_id": charge_id,
            "stars": stars,
            "vip_until": vip_until.isoformat(),
        }).execute()
    except Exception as e:
        logger.error(f"db_log_vip_payment({tid}, {charge_id}): {e}")


def db_get_jobs_for_city(city, limit=150, hours=24):
    """С автоповтором на любые сетевые ошибки"""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    fields = "id, external_id, title, city, salary, url, source, umowa, etat, extra, created_at"
    for attempt in range(3):
        try:
            if city == "all":
                r = supabase.table("jobs").select(fields).gt("created_at", cutoff).order("created_at", desc=True).limit(limit).execute()
                return r.data or []

            slug = get_city_slug(city)
            r = supabase.table("jobs") \
                .select(fields) \
                .or_(f"city.ilike.%{city}%,city.ilike.%{slug}%") \
                .gt("created_at", cutoff) \
                .order("created_at", desc=True) \
                .limit(limit) \
                .execute()
            return r.data or []
        except Exception as e:
            err_text = str(e)
            if ("errno 11" in err_text.lower() or "temporarily unavailable" in err_text.lower()) and attempt < 2:
                time.sleep(0.3 * (attempt + 1))
                continue
            logger.error(f"db_get_jobs_for_city error: {e}")
            return []
    return []


def db_get_bot_stats() -> dict:
    """Возвращает реальную статистику зарегистрированных и активных людей"""
    for attempt in range(3):
        try:
            total_res = supabase.table("users").select("telegram_id", count="exact").limit(1).execute()
            active_res = supabase.table("users").select("telegram_id", count="exact").eq("is_active", True).limit(1).execute()
            
            total = total_res.count if total_res.count is not None else 0
            active = active_res.count if active_res.count is not None else 0
            
            return {"total": total, "active": active}
        except Exception as e:
            if attempt < 2:
                time.sleep(0.5)
                continue
            logger.error(f"db_get_bot_stats error: {e}")
            return {"total": 0, "active": 0}
    return {"total": 0, "active": 0}


# ==================== LEAD CAPTURE: DB HELPERS ====================

def db_get_job_by_id(job_id):
    """Подтягивает title/url вакансии по id — для контекста рекрутеру внутри заявки."""
    for attempt in range(3):
        try:
            r = supabase.table("jobs").select("id,title,url,city").eq("id", job_id).limit(1).execute()
            return r.data[0] if r and r.data else None
        except Exception as e:
            if attempt < 2:
                time.sleep(0.5)
                continue
            logger.error(f"db_get_job_by_id error: {e}")
            return None
    return None


def db_count_leads_today(user_id: int) -> int:
    """Считает заявки пользователя за последние 24 часа — защита от спама (лимит LEAD_LIMIT_PER_DAY)."""
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    for attempt in range(3):
        try:
            r = (
                supabase.table("leads")
                .select("id", count="exact")
                .eq("user_id", user_id)
                .gte("created_at", since)
                .execute()
            )
            if r.count is not None:
                return r.count
            return len(r.data) if r.data else 0
        except Exception as e:
            if attempt < 2:
                time.sleep(0.5)
                continue
            logger.error(f"db_count_leads_today error for {user_id}: {e}")
            return 0
    return 0


def db_create_lead(record: dict):
    """Создаёт новую заявку. Возвращает вставленную строку (с id) или None при ошибке."""
    for attempt in range(3):
        try:
            r = supabase.table("leads").insert(record).execute()
            return r.data[0] if r and r.data else None
        except Exception as e:
            # Колонки source_channel ещё нет в таблице — не теряем заявку, сохраняем без неё
            if "source_channel" in str(e) and "source_channel" in record:
                logger.warning("leads.source_channel column is missing; saving lead without source")
                record = {k: v for k, v in record.items() if k != "source_channel"}
                continue
            if attempt < 2:
                time.sleep(0.5)
                continue
            logger.error(f"db_create_lead error: {e}")
            return None
    return None


def db_update_lead(lead_id, user_id: int, fields: dict) -> bool:
    """Обновляет заявку. eq(user_id) не даёт отредактировать чужую заявку по чужому id."""
    for attempt in range(3):
        try:
            r = (
                supabase.table("leads")
                .update(fields)
                .eq("id", lead_id)
                .eq("user_id", user_id)
                .execute()
            )
            return bool(r.data)
        except Exception as e:
            if attempt < 2:
                time.sleep(0.5)
                continue
            logger.error(f"db_update_lead error for lead {lead_id}: {e}")
            return False
    return False


def db_delete_lead(lead_id, user_id: int) -> bool:
    """Удаляет заявку. eq(user_id) не даёт удалить чужую заявку по чужому id."""
    for attempt in range(3):
        try:
            r = (
                supabase.table("leads")
                .delete()
                .eq("id", lead_id)
                .eq("user_id", user_id)
                .execute()
            )
            return bool(r.data)
        except Exception as e:
            if attempt < 2:
                time.sleep(0.5)
                continue
            logger.error(f"db_delete_lead error for lead {lead_id}: {e}")
            return False
    return False


# ==================== GITHUB TRIGGER ====================

async def trigger_scraper_for_city(city: str) -> bool:
    if not GITHUB_TRIGGER_TOKEN or not GITHUB_OWNER or not GITHUB_REPO:
        return False

    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/actions/workflows/{GITHUB_WORKFLOW_FILE}/dispatches"
    headers = {
        "Authorization": f"Bearer {GITHUB_TRIGGER_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload = {"ref": GITHUB_REF, "inputs": {"city": city}}

    try:
        async with ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, timeout=30) as resp:
                return resp.status in (200, 201, 204)
    except Exception:
        return False


async def wait_for_city_jobs(city: str, attempts: int = 10, delay: int = 6):
    for i in range(attempts):
        await asyncio.sleep(delay)
        jobs = await asyncio.to_thread(db_get_jobs_for_city, city, 150, 1)
        if jobs:
            return jobs
    return []


# ==================== SIGNATURE & ANTI-SPAM PROTECTION ====================

def verify_telegram_webapp_data(init_data: str, token: str) -> dict:
    """
    Валидирует переданные initData от Telegram с помощью HMAC-SHA256,
    гарантируя защиту от накрутки и взлома user_id.
    """
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data))
        if "hash" not in parsed:
            return {}
        
        data_hash = parsed.pop("hash")
        sorted_keys = sorted(parsed.keys())
        data_check_string = "\n".join([f"{k}={parsed[k]}" for k in sorted_keys])
        
        secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        
        if calculated_hash == data_hash:
            return json.loads(parsed.get("user", "{}"))
    except Exception as e:
        logger.error(f"Error validating telegram initData: {e}")
    return {}


def is_upload_allowed(user_id: int) -> bool:
    """
    Проверяет лимит создания резюме (максимум 3 резюме в сутки).
    """
    now = datetime.now(timezone.utc)
    if user_id not in CV_LIMIT_TRACKER:
        CV_LIMIT_TRACKER[user_id] = []
    
    # Очищаем старые временные метки (старше 24 часов)
    CV_LIMIT_TRACKER[user_id] = [t for t in CV_LIMIT_TRACKER[user_id] if now - t < timedelta(days=1)]
    
    if len(CV_LIMIT_TRACKER[user_id]) >= 3:
        return False
        
    CV_LIMIT_TRACKER[user_id].append(now)
    return True


# ==================== WEB SERVER (УМНАЯ СИНХРОНИЗАЦИЯ С СОВМЕСТИМОСТЬЮ CORS) ====================

async def health_check(request):
    return web.Response(text="OK", status=200)


async def vip_status_handler(request: web.Request):
    """
    Отдаёт веб-приложению (конструктору резюме) статус VIP по telegram_id,
    чтобы фронтенд мог показать/скрыть доступ к VIP-шаблонам.
    """
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Requested-With",
    }

    if request.method == "OPTIONS":
        return web.Response(status=200, headers=headers)

    try:
        uid_param = request.query.get("uid") or request.query.get("user_id")
        if not uid_param:
            return web.json_response({"error": "missing_uid"}, status=400, headers=headers)

        try:
            user_id = int(str(uid_param).strip())
        except ValueError:
            return web.json_response({"error": "invalid_uid"}, status=400, headers=headers)

        is_vip = await asyncio.to_thread(db_is_vip, user_id)
        return web.json_response({"is_vip": is_vip}, headers=headers)
    except Exception as e:
        logger.error(f"Error in vip_status_handler: {e}")
        return web.json_response({"error": str(e)}, status=500, headers=headers)


async def upload_cv_handler(request: web.Request):
    """
    Принимает Blob-файл напрямую с Netlify без левых файлообменников,
    проверяет подпись Telegram, лимиты, и отправляет резюме напрямую в чат.
    """
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Requested-With",
    }
    
    if request.method == "OPTIONS":
        return web.Response(status=200, headers=headers)
        
    try:
        reader = await request.post()
        init_data = reader.get("init_data")
        user_id_param = reader.get("user_id") or reader.get("uid")
        file_field = reader.get("file")
        filename = reader.get("filename", "CV_Resume.pdf")
        tpl = str(reader.get("tpl") or "").strip()
        
        if not file_field:
            return web.json_response({"error": "missing_parameters"}, status=400, headers=headers)
            
        user_id = None

        # 1. Сначала пробуем валидацию крипто-подписи Telegram (если init_data передан)
        if init_data:
            user_data = verify_telegram_webapp_data(init_data, BOT_TOKEN)
            if user_data and "id" in user_data:
                user_id = user_data["id"]

        # 2. Если init_data пустой, берем прямой user_id из query-параметра
        if not user_id and user_id_param:
            try:
                user_id = int(str(user_id_param).strip())
            except ValueError:
                pass

        if not user_id:
            return web.json_response({"error": "unauthorized"}, status=401, headers=headers)

        # Серверная защита VIP-шаблонов: даже если фронтенд обойти, здесь всё равно проверим права
        if tpl in VIP_ONLY_CV_TEMPLATES:
            is_vip = await asyncio.to_thread(db_is_vip, user_id)
            if not is_vip:
                return web.json_response({"error": "vip_required"}, status=403, headers=headers)

        # Защита от лимитов (макс 3 резюме в день)
        if not is_upload_allowed(user_id):
            return web.json_response({"error": "limit_exceeded"}, status=429, headers=headers)
            
        # Бронебойное чтение байтов
        file_bytes = b""
        if isinstance(file_field, web.FileField):
            try:
                file_bytes = file_field.file.read()
            except Exception:
                pass
            if not file_bytes:
                try:
                    file_bytes = file_field.value
                except Exception:
                    pass
        elif isinstance(file_field, (bytes, bytearray)):
            file_bytes = bytes(file_field)
            
        if not file_bytes:
            return web.json_response({"error": "empty_file"}, status=400, headers=headers)

        doc = BufferedInputFile(file_bytes, filename=str(filename))
        
        lang = await asyncio.to_thread(get_user_lang, user_id)
        msg_caption = {
            "ru": "📄 <b>Ваше резюме успешно создано!</b>\nФайл прикреплен ниже 👇",
            "pl": "📄 <b>Twoje CV zostało pomyślnie utworzone!</b>\nPlik znajduje się poniżej 👇",
            "ua": "📄 <b>Ваше резюме успішно створено!</b>\nФайл прикріплено нижче 👇"
        }.get(lang, "📄 <b>Ваше резюме готово!</b>")
        
        await bot.send_document(chat_id=user_id, document=doc, caption=msg_caption, parse_mode="HTML")
        logger.info(f"✅ Резюме успешно доставлено юзеру {user_id}")
        return web.json_response({"success": True}, headers=headers)
        
    except Exception as e:
        logger.error(f"Error in upload_cv_handler: {e}")
        return web.json_response({"error": str(e)}, status=500, headers=headers)


def _lead_cors_headers(methods: str) -> dict:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": methods,
        "Access-Control-Allow-Headers": "Content-Type, X-Requested-With",
    }


def _resolve_lead_user_id(payload: dict):
    """
    Определяет telegram_id автора заявки: сначала пробуем криптографическую подпись initData
    (надёжно, не подделать), и только если её нет — берём user_id напрямую из тела запроса.
    """
    init_data = payload.get("init_data") or ""
    if init_data:
        user_data = verify_telegram_webapp_data(init_data, BOT_TOKEN)
        if user_data and "id" in user_data:
            return user_data["id"]

    raw_uid = payload.get("user_id")
    if raw_uid:
        try:
            return int(str(raw_uid).strip())
        except ValueError:
            return None
    return None


async def lead_capture_handler(request: web.Request):
    """
    Принимает новую заявку с лид-формы (кнопка "Inne oferty pracy" под вакансией).
    Проверяет подпись Telegram, обязательные поля, лимит в сутки, сохраняет в Supabase (leads)
    и подтверждает пользователю в чате. Заявки продаются рекрутерам — это финансовая часть бота.
    """
    headers = _lead_cors_headers("POST, OPTIONS")
    if request.method == "OPTIONS":
        return web.Response(status=200, headers=headers)

    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": "invalid_json"}, status=400, headers=headers)

    user_id = _resolve_lead_user_id(payload)
    if not user_id:
        return web.json_response({"error": "unauthorized"}, status=401, headers=headers)

    name = str(payload.get("name") or "").strip()[:150]
    phone = str(payload.get("phone") or "").strip()[:30]
    city = str(payload.get("city") or "").strip()[:100]
    status = str(payload.get("status") or "").strip()
    comment = str(payload.get("comment") or "").strip()[:500]
    consent = bool(payload.get("consent"))
    job_id_raw = payload.get("job_id")
    job_id = str(job_id_raw).strip() if job_id_raw else None
    source_url = str(payload.get("source_url") or "").strip()[:2048]

    # Источник лида: берём из start_param, подписанного Telegram (job_<id>_<метка>), а не из тела формы
    sp_job_id, source_channel = parse_lead_start_param(get_verified_start_param(payload))
    if sp_job_id:
        job_id = sp_job_id

    if (
        len(name) < 2
        or len(phone.replace(" ", "")) < 9
        or len(city) < 2
        or status not in LEAD_STATUS_VALUES
        or not consent
    ):
        return web.json_response({"error": "invalid_fields"}, status=400, headers=headers)

    try:
        leads_today = await asyncio.to_thread(db_count_leads_today, user_id)
        if leads_today >= LEAD_LIMIT_PER_DAY:
            return web.json_response({"error": "limit_exceeded"}, status=429, headers=headers)

        job_title, job_url_from_db = None, None
        if job_id:
            job = await asyncio.to_thread(db_get_job_by_id, job_id)
            if job:
                job_title = job.get("title")
                job_url_from_db = job.get("url")

        record = {
            "user_id": user_id,
            "name": name,
            "phone": phone,
            "city": city,
            "status": status,
            "comment": comment,
            "job_id": job_id,
            "job_title": job_title,
            "source_url": source_url or job_url_from_db,
            "source_channel": source_channel,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        created = await asyncio.to_thread(db_create_lead, record)
        if not created:
            return web.json_response({"error": "db_error"}, status=500, headers=headers)

        try:
            lang = await asyncio.to_thread(get_user_lang, user_id)
            confirm_text = {
                "ru": "✅ <b>Заявка отправлена!</b>\nРекрутер свяжется с тобой по телефону в ближайшее время.",
                "pl": "✅ <b>Zgłoszenie wysłane!</b>\nRekruter skontaktuje się z Tobą telefonicznie.",
                "ua": "✅ <b>Заявку надіслано!</b>\nРекрутер зв'яжеться з тобою телефоном найближчим часом.",
            }.get(lang, "✅ <b>Zgłoszenie wysłane!</b>")
            await bot.send_message(user_id, confirm_text, parse_mode="HTML")
        except Exception:
            pass  # подтверждение — не критично, заявка уже сохранена

        return web.json_response({"success": True, "lead_id": created.get("id")}, headers=headers)

    except Exception as e:
        logger.error(f"Error in lead_capture_handler: {e}")
        return web.json_response({"error": str(e)}, status=500, headers=headers)


async def lead_capture_item_handler(request: web.Request):
    """Редактирование (PATCH) и удаление (DELETE) уже отправленной заявки — вызывается со страниц Edit/Delete формы."""
    headers = _lead_cors_headers("PATCH, DELETE, OPTIONS")
    if request.method == "OPTIONS":
        return web.Response(status=200, headers=headers)

    lead_id = request.match_info.get("lead_id")

    try:
        payload = await request.json()
    except Exception:
        payload = {}

    user_id = _resolve_lead_user_id(payload)
    if not user_id:
        return web.json_response({"error": "unauthorized"}, status=401, headers=headers)

    try:
        if request.method == "DELETE":
            ok = await asyncio.to_thread(db_delete_lead, lead_id, user_id)
            if not ok:
                return web.json_response({"error": "not_found"}, status=404, headers=headers)
            return web.json_response({"success": True}, headers=headers)

        # PATCH
        fields = {}
        for key in ("name", "phone", "city", "status", "comment"):
            if key in payload:
                fields[key] = str(payload[key]).strip()[:500]

        if "status" in fields and fields["status"] not in LEAD_STATUS_VALUES:
            return web.json_response({"error": "invalid_fields"}, status=400, headers=headers)
        if not fields:
            return web.json_response({"error": "nothing_to_update"}, status=400, headers=headers)

        fields["updated_at"] = datetime.now(timezone.utc).isoformat()
        ok = await asyncio.to_thread(db_update_lead, lead_id, user_id, fields)
        if not ok:
            return web.json_response({"error": "not_found"}, status=404, headers=headers)
        return web.json_response({"success": True, "lead_id": lead_id}, headers=headers)

    except Exception as e:
        logger.error(f"Error in lead_capture_item_handler: {e}")
        return web.json_response({"error": str(e)}, status=500, headers=headers)


async def start_web_server():
    app = web.Application(client_max_size=1024**2 * 50)
    app.router.add_get("/", health_check)
    app.router.add_get("/ping", health_check)
    app.router.add_get("/health", health_check)
    app.router.add_post("/api/upload_cv", upload_cv_handler)
    app.router.add_options("/api/upload_cv", upload_cv_handler)
    app.router.add_get("/api/vip_status", vip_status_handler)
    app.router.add_options("/api/vip_status", vip_status_handler)
    app.router.add_post("/api/lead_capture", lead_capture_handler)
    app.router.add_options("/api/lead_capture", lead_capture_handler)
    app.router.add_patch("/api/lead_capture/{lead_id}", lead_capture_item_handler)
    app.router.add_delete("/api/lead_capture/{lead_id}", lead_capture_item_handler)
    app.router.add_options("/api/lead_capture/{lead_id}", lead_capture_item_handler)
    
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"🌐 Web server started on port {port}")


# ==================== FORMAT & SEND ====================

# Текст кнопки со ссылкой на вакансию (единый для всех сообщений)
JOB_BUTTON_TEXT = "🔗 Przejdź do oferty"


def is_valid_job_url(url) -> bool:
    """Telegram принимает в url-кнопках только http(s)-ссылки с доменом, до 2048 символов."""
    if not url or not isinstance(url, str):
        return False
    url = url.strip()
    if not url or len(url) > 2048:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def lead_source_tag(chat_id) -> str:
    """
    Метка источника лида для start_param: slug города канала/группы из CHANNELS_MAPPING
    (poznan, krakow, ...), "channel" для неизвестного отрицательного chat_id, "bot" для личных сообщений.
    """
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return "bot"
    if cid >= 0:
        return "bot"
    for city, cfg in CHANNELS_MAPPING.items():
        if cfg.get("id") == cid:
            return re.sub(r"[^a-z0-9]", "", _fold(cfg.get("city", city))) or "channel"
    return "channel"


def parse_lead_start_param(sp):
    """
    Разбирает start_param формы: "job_833100_poznan" -> ("833100", "poznan"),
    "job_833100" -> ("833100", None), всё остальное -> (None, None).
    """
    m = re.match(r"^job_(\d+)(?:_([a-z0-9-]+))?$", str(sp or ""))
    if not m:
        return None, None
    return m.group(1), m.group(2)


def get_verified_start_param(payload: dict):
    """
    start_param из initData, ПОДПИСАННОГО Telegram (подделать нельзя).
    Если подписи нет или она неверна — None.
    """
    init_data = payload.get("init_data") or ""
    if not init_data or not verify_telegram_webapp_data(init_data, BOT_TOKEN):
        return None
    try:
        return dict(urllib.parse.parse_qsl(init_data)).get("start_param") or None
    except Exception:
        return None


def build_lead_app_url(job_id, source=None):
    """
    Собирает обычную https-ссылку на Mini App лид-формы: https://t.me/<бот>/<app>?startapp=job_<id>.
    ВАЖНО: это url-кнопка, а не WebAppInfo — так она открывается и из постов в каналах-сателлитах.
    Telegram сам подставит подписанный initData того, кто нажал, а start_param (job_<id>)
    прилетит в tg.initDataUnsafe.start_param внутри формы.
    Возвращает None, если бот не резолвнул свой username или не задан LEAD_APP_SHORT_NAME —
    тогда кнопка просто не добавляется (сообщение уйдёт с одной кнопкой на вакансию, как раньше).
    """
    if not BOT_USERNAME or not LEAD_APP_SHORT_NAME:
        return None
    base = f"job_{job_id}" if job_id is not None else "lead"
    if source and job_id is not None:
        base = f"{base}_{source}"  # job_<id>_<метка источника>, напр. job_833100_poznan
    payload = re.sub(r"[^A-Za-z0-9_-]", "", base)[:64]
    return f"https://t.me/{BOT_USERNAME}/{LEAD_APP_SHORT_NAME}?startapp={payload}"


def get_job_keyboard(job_url, job_id=None, with_lead: bool = False, button_text: str = JOB_BUTTON_TEXT, lead_source=None):
    """
    Собирает inline-клавиатуру вакансии:
      1) кнопка-ссылка на саму вакансию (как раньше),
      2) кнопка-ссылка на лид-форму (Mini App), если она сконфигурирована.
    Возвращает None, только если обе кнопки недоступны — тогда сообщение уходит без клавиатуры.
    Универсальный билдер: используется и для одиночных вакансий, и для дайджестов/каналов.
    """
    rows = []

    if is_valid_job_url(job_url):
        safe_url = job_url.strip().replace(" ", "%20")
        rows.append([InlineKeyboardButton(text=button_text, url=safe_url)])

    lead_url = build_lead_app_url(job_id, lead_source) if with_lead else None
    if lead_url:
        rows.append([InlineKeyboardButton(text=LEAD_BUTTON_TEXT, url=lead_url)])

    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Хэштеги источников. Порядок важен: "infopraca" проверяем раньше "praca".
# Сравнение по "contains" нормализованного названия — работает и для "Praca.pl",
# и для старых значений, где вместо названия была ссылка (https://www.praca.pl/...).
SOURCE_HASHTAGS = [
    ("infopraca", "#Infopraca"),
    ("gowork", "#GoWork"),
    ("rocketjobs", "#RocketJobs"),
    ("lento", "#Lento"),
    ("olx", "#OLX"),
    ("aplikuj", "#Aplikuj"),
    ("praca", "#PracaPL"),
]

def source_hashtag(source) -> str:
    key = re.sub(r"[^a-z0-9]", "", str(source or "").lower())
    if not key:
        return ""
    for needle, tag in SOURCE_HASHTAGS:
        if needle in key:
            return tag
    return ""


def format_job(job, footer_tag=None):
    """
    Карточка вакансии: заголовок сверху, все подробности внутри цитаты blockquote.
    Ссылки на вакансию в тексте нет — она вынесена в inline-кнопку (см. get_job_keyboard).
    Спецсимволы HTML экранируются через html.escape.
    """
    def clean(text):
        if not text:
            return ""
        cleaned = strip_html(str(text))
        return html.escape(cleaned)

    title = clean(job.get('title')) or "Без названия"
    ut = UMOWY_DISPLAY.get(job.get("umowa")) or job.get("umowa")
    et = ETAT_DISPLAY.get(job.get("etat")) or job.get("etat")

    details = []
    if ut:
        details.append(f"📄 {clean(ut)}")
    if et:
        details.append(f"⏰ <u>{clean(et)}</u>")
    if job.get("city"):
        details.append(f"📍 {clean(job['city'])}")
    if job.get("salary"):
        details.append(f"💰 {clean(job['salary'])}")

    # Доп. пометки (praca od zaraz, bez doświadczenia...) — только у Aplikuj, через запятую
    if "aplikuj" in str(job.get("source") or "").lower() and job.get("extra"):
        extras = [clean(x) for x in str(job["extra"]).split(",")]
        extras = [x for x in extras if x]
        if extras:
            extras[0] = extras[0][:1].upper() + extras[0][1:]
            details.append(f"💬 {', '.join(extras)}")

    tag = source_hashtag(job.get("source"))
    if tag:
        details.append(f"📌 {tag}")

    quote_content = "\n".join(details)

    # Подпись внизу: в своих каналах — тег канала, в чужих (Познань, Быдгощ ветка) и в боте — тег бота
    footer_user = footer_tag or "szukam_pracy_bot"
    message = (
        f"💼 <b>{title}</b>\n"
        f"<blockquote>{quote_content}</blockquote>\n"
        f"<a href='https://t.me/{footer_user}'>@{footer_user}</a> — Świeże oferty pracy 🇵🇱"
    )

    return message.strip()


def channel_footer_tag(chat_id):
    """Тег канала для подписи под вакансией. None -> тег бота (ЛС, Познань, Быдгощ ua и любые каналы без ключа tag)."""
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return None
    for cfg in CHANNELS_MAPPING.values():
        if cfg.get("id") == cid:
            return cfg.get("tag")
    return None


def _lead_due(chat_id) -> bool:
    """True, если следующая карточка в этом чате должна получить кнопку анкеты (каждая LEAD_EVERY_N-я)."""
    n = LEAD_EVERY_N_OVERRIDE.get(chat_id, LEAD_EVERY_N)
    return (_lead_sent_counter.get(chat_id, 0) + 1) % n == 0


async def send_job_card(chat_id, job, lead_allowed: bool = True, **kwargs):
    """
    Отправляет карточку вакансии с кнопкой-ссылкой.
    Если ссылка битая/отсутствует — шлёт без кнопки.
    Если Telegram всё же отклонил кнопку (BUTTON_URL_INVALID) — повторяет отправку без неё.
    Остальные ошибки (RetryAfter, Forbidden и т.д.) пробрасываются наверх как раньше.
    """
    url = job.get("url")
    show_lead = lead_allowed and _lead_due(chat_id)
    kb = get_job_keyboard(url, job.get("id"), with_lead=show_lead, lead_source=lead_source_tag(chat_id))
    if show_lead:
        if build_lead_app_url(job.get("id")):
            logger.info(f"📝 Lead button added for chat {chat_id}, job {job.get('id')}")
        else:
            logger.warning(f"📝 Lead button due for chat {chat_id} but NOT built: username={BOT_USERNAME!r}, app={LEAD_APP_SHORT_NAME!r}")
    if kb is None:
        logger.warning(f"Job {job.get('id')}: invalid or missing url ({url!r}), sending without button")

    try:
        try:
            result = await bot.send_message(
                chat_id,
                format_job(job, footer_tag=channel_footer_tag(chat_id)),
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=kb,
                **kwargs,
            )
        except TelegramBadRequest as e:
            if kb is not None and "BUTTON_URL_INVALID" in str(e).upper():
                logger.warning(f"Job {job.get('id')}: Telegram rejected button url {url!r}, resending without button")
                result = await bot.send_message(
                    chat_id,
                    format_job(job, footer_tag=channel_footer_tag(chat_id)),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    **kwargs,
                )
            else:
                raise
        if lead_allowed:
            _lead_sent_counter[chat_id] = _lead_sent_counter.get(chat_id, 0) + 1
        return result
    except TelegramBadRequest:
        raise


async def send_promo(chat_id, lang="ru"):
    """Рекламное сообщение с VIP (закрепляется в чате). Тем, у кого VIP уже есть, не показываем."""
    try:
        if await asyncio.to_thread(db_is_vip, chat_id):
            return
        sent_msg = await bot.send_message(
            chat_id, vip_t(lang, "vip_promo"),
            reply_markup=kb_vip_promo(lang), parse_mode="HTML"
        )
        try:
            await bot.pin_chat_message(chat_id=chat_id, message_id=sent_msg.message_id, disable_notification=True)
        except Exception:
            pass
    except Exception as e:
        logger.error(f"promo error: {e}")


async def send_jobs_to_user(tid, jobs, user_filter=None, limit=15, is_initial=False, is_vip=False, olx_cap=None):
    async with get_user_lock(tid):
        sent, sf, ss, blocked, vip_only = 0, 0, 0, 0, 0
        olx_sent, olx_capped = 0, 0
        jobs = sort_by_priority(jobs)

        # Получаем историю отправки с предохранителем
        already_sent_ids = await asyncio.to_thread(
            db_get_sent_job_ids, tid, [j["id"] for j in jobs if j.get("id") is not None]
        )
        
        # ЕСЛИ БЫЛ СБОЙ СЕТИ И БАЗА НЕ ОТВЕТИЛА — ПРОПУСКАЕМ ЮЗЕРА (НОЛЬ СПАМА ДУБЛЯМИ!)
        if already_sent_ids is None:
            logger.warning(f"⚠️ Skipping user {tid} in this cycle due to DB history fetch error.")
            return 0

        sent_job_ids_batch = []

        # Лимит OLX за цикл: из подходящих этому юзеру вакансий OLX оставляем olx_cap лучших,
        # все остальные ВЫБРАСЫВАЕМ (помечаем отправленными), чтобы не возвращались в следующих циклах.
        olx_discard_ids = []
        if olx_cap is not None:
            olx_kept = 0
            for job in jobs:  # jobs уже отсортированы по приоритету
                jid = job.get("id")
                if jid is None or jid in already_sent_ids or not is_olx_source(job.get("source")):
                    continue
                if is_invalid_olx_url(job.get("url")) or is_delivery_job(job):
                    continue
                if user_filter and not job_matches_filter(job, user_filter):
                    continue
                if olx_kept < olx_cap:
                    olx_kept += 1
                else:
                    olx_discard_ids.append(jid)
        olx_discard_set = set(olx_discard_ids)

        for job in jobs:
            if sent >= limit:
                break

            job_id = job.get("id")
            if job_id is None:
                continue

            if job_id in olx_discard_set:
                olx_capped += 1
                continue

            # GoWork / Infopraca — только для VIP (не помечаем как отправленные: после покупки VIP они дойдут)
            if not is_vip and is_vip_source(job.get("source")):
                vip_only += 1
                continue

            if is_invalid_olx_url(job.get("url")):
                continue

            if is_delivery_job(job):
                blocked += 1
                continue

            if user_filter and not job_matches_filter(job, user_filter):
                sf += 1
                continue

            if job_id in already_sent_ids:
                ss += 1
                continue

            try:
                await send_job_card(tid, job)
                sent_job_ids_batch.append(job_id)
                already_sent_ids.add(job_id)
                sent += 1
                if is_olx_source(job.get("source")):
                    olx_sent += 1

                await asyncio.sleep(0.05)

            except TelegramRetryAfter as e:
                retry_after = max(1, int(getattr(e, "retry_after", 1)))
                logger.warning(f"Telegram rate limit for {tid}; sleeping {retry_after}s")
                await asyncio.sleep(retry_after)
                try:
                    await send_job_card(tid, job)
                    sent_job_ids_batch.append(job_id)
                    already_sent_ids.add(job_id)
                    sent += 1
                    if is_olx_source(job.get("source")):
                        olx_sent += 1
                except TelegramForbiddenError:
                    logger.warning(f"send to {tid}: bot was blocked by user")
                    await asyncio.to_thread(db_set_user_active, tid, False)
                    await asyncio.to_thread(db_delete_filter, tid)
                    blocked += 1
                    break
                except Exception as retry_error:
                    logger.warning(f"retry send to {tid} error: {retry_error}")
                    break

            except TelegramForbiddenError:
                logger.warning(f"send to {tid}: bot was blocked by user")
                await asyncio.to_thread(db_set_user_active, tid, False)
                await asyncio.to_thread(db_delete_filter, tid)
                blocked += 1
                break

            except Exception as e:
                logger.warning(f"send to {tid} error: {e}")
                break

        if olx_discard_ids:
            await asyncio.to_thread(db_mark_sent_batch, tid, olx_discard_ids)
            logger.info(f"User {tid}: OLX cap={olx_cap}, discarded {len(olx_discard_ids)} extra OLX jobs")

        if sent_job_ids_batch:
            ok = await asyncio.to_thread(db_mark_sent_batch, tid, sent_job_ids_batch)
            if not ok:
                logger.error(
                    f"sent_jobs insert failed for {tid}; {len(sent_job_ids_batch)} jobs "
                    "were delivered but not marked as sent"
                )

        logger.info(
            f"User {tid}: Sent={sent} filtered={sf} already={ss} blocked={blocked} vip_only_skipped={vip_only} vip={is_vip}"
        )

        if is_initial:
            lang = await asyncio.to_thread(get_user_lang, tid)
            if sent > 0:
                try:
                    await bot.send_message(tid, t(lang, "after_initial"))
                except Exception:
                    pass
            else:
                try:
                    await bot.send_message(tid, t(lang, "no_jobs"))
                except Exception:
                    pass

        return sent


# ==================== AUTO-POSTING TO CHANNELS ====================

# Необязательные опции канала в CHANNELS_MAPPING:
#   "interval_hours": 2.5  — постить не чаще, чем раз в N часов (по умолчанию — каждый цикл, раз в 15 мин)
#   "silent": True         — отправлять без звука (disable_notification=True)
#   "active_hours": (9, 21) — постить только с 09:00 до 21:00 по Варшаве (вне окна канал молчит)
# Время последнего поста хранится в памяти: после рестарта бота первый пост уйдёт сразу, дальше — по интервалу.
_channel_last_post: dict = {}

async def post_jobs_to_channels():
    """
    Фоновая задача автопостинга свежих вакансий в Telegram-каналы сателлиты.
    """
    logger.info("📢 Starting channel auto-posting process...")
    for city, config in CHANNELS_MAPPING.items():
        try:
            # Извлекаем параметры конфигурации каждого канала
            channel_id = config["id"]
            limit = config.get("limit", 5)
            thread_id = config.get("thread_id", None)
            interval_h = config.get("interval_hours")
            # По умолчанию все каналы теперь тихие (без звука/вибрации).
            # Чтобы вернуть звук для конкретного канала — добавь ему "silent": False.
            silent = config.get("silent", True)

            # Тихие часы: вне окна active_hours (время Варшавы) канал не трогаем
            active_hours = config.get("active_hours")
            if active_hours:
                hour_now = datetime.now(ZoneInfo("Europe/Warsaw")).hour
                if not (active_hours[0] <= hour_now < active_hours[1]):
                    continue

            # Троттлинг: канал с interval_hours пропускаем, пока не прошёл интервал с прошлого поста
            if interval_h:
                last = _channel_last_post.get(channel_id)
                if last and (datetime.now(timezone.utc) - last) < timedelta(hours=interval_h) - timedelta(seconds=60):
                    continue

            # Сначала ОБЯЗАТЕЛЬНО регистрируем канал в таблице users,
            # чтобы удовлетворить ограничение внешнего ключа (Foreign Key) в sent_jobs.
            await asyncio.to_thread(db_upsert_user, channel_id, f"Channel_{city}")

            # Забираем вакансии за последние 2 часа (СВЕЖАК!), убирая отправку старья
            # Для каналов с интервалом окно свежести = интервал + 1 ч, иначе вакансии между постами потеряются
            window_h = max(2, interval_h + 1) if interval_h else 2
            jobs = await asyncio.to_thread(db_get_jobs_for_city, config.get("city", city), limit=50, hours=window_h)
            if not jobs:
                continue

            already_sent_ids = await asyncio.to_thread(
                db_get_sent_job_ids, channel_id, [j["id"] for j in jobs if j.get("id") is not None]
            )
            if already_sent_ids is None:
                continue

            sent_count = 0
            sent_job_ids_batch = []
            skipped_job_ids_batch = []

            # 1. Сначала отфильтровываем дубликаты
            new_jobs = []
            for job in reversed(jobs):
                job_id = job.get("id")
                if job_id is None or job_id in already_sent_ids:
                    continue
                if is_invalid_olx_url(job.get("url")) or is_delivery_job(job):
                    continue
                if not CHANNELS_ALLOW_VIP_SOURCES and is_vip_source(job.get("source")):
                    continue
                # B2B и Staż не постим в каналы крупных городов
                if is_blocked_umowa_for_channel(job, config.get("city", city)):
                    continue
                new_jobs.append(job)

            # Лучшие (зарплата + умова + неполный етат) — первыми, стройка/курьеры — в конец
            new_jobs = sort_by_priority(new_jobs)
            olx_cap = olx_cap_for_city(config.get("city", city))
            olx_sent = 0

            # 2. Идем по списку уникальных свежих вакансий
            for job in new_jobs:
                job_id = job["id"]
                # Лимит OLX за цикл: лишние ВЫБРАСЫВАЕМ (помечаем отправленными), в следующих циклах их не будет
                if olx_cap is not None and is_olx_source(job.get("source")) and olx_sent >= olx_cap:
                    skipped_job_ids_batch.append(job_id)
                    continue
                if sent_count < limit:
                    # Отправляем только до достижения лимита
                    try:
                        await send_job_card(
                            channel_id, job,
                            lead_allowed=config.get("lead_button", True),
                            message_thread_id=thread_id,
                            disable_notification=silent,
                        )
                        sent_job_ids_batch.append(job_id)
                        already_sent_ids.add(job_id)
                        sent_count += 1
                        if is_olx_source(job.get("source")):
                            olx_sent += 1
                        await asyncio.sleep(3.0)
                    except Exception as post_error:
                        logger.error(f"Failed to send post to channel {channel_id}: {post_error}")
                        break
                else:
                    # Остальные помечаем как "отправленные" (записываем в базу, чтобы не всплывали в следующем цикле)
                    skipped_job_ids_batch.append(job_id)

            # 3. Фиксируем и отправленные, и пропущенные вакансии в Supabase
            if sent_count > 0:
                _channel_last_post[channel_id] = datetime.now(timezone.utc)

            all_to_mark = sent_job_ids_batch + skipped_job_ids_batch
            if all_to_mark:
                await asyncio.to_thread(db_mark_sent_batch, channel_id, all_to_mark)
                logger.info(f"📢 Posted {sent_count} jobs and skipped {len(skipped_job_ids_batch)} jobs into channel/topic: {channel_id}")

        except Exception as city_error:
            logger.error(f"Error in channel posting for city {city}: {city_error}")


# ==================== KEYBOARDS ====================

def kb_lang():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🇷🇺 RU", callback_data="l_ru"),
        InlineKeyboardButton(text="🇵🇱 PL", callback_data="l_pl"),
        InlineKeyboardButton(text="🇺🇦 UA", callback_data="l_ua"),
    ]])


def kb_cities(lang):
    rows, row = [], []
    for name, key in CITIES:
        row.append(InlineKeyboardButton(text=name, callback_data=f"c_{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text=t(lang, "btn_all"), callback_data="c_all")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_etat(lang, sel):
    f = "✅ " if sel.get("full") else "☐ "
    p = "✅ " if sel.get("part") else "☐ "
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{f}Pełny etat", callback_data="e_full")],
        [InlineKeyboardButton(text=f"{p}Niepełny etat", callback_data="e_part")],
        [InlineKeyboardButton(text=t(lang, "btn_done"), callback_data="e_done")],
    ])


def kb_umowa():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=n, callback_data=f"u_{v}")] for n, v in UMOWY
    ])


def kb_active_menu(lang="ru", tid=None):
    web_url = f"https://myworkcvapp.netlify.app/index.html?uid={tid}" if tid else "https://myworkcvapp.netlify.app/index.html"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t(lang, "btn_reset")), KeyboardButton(text=t(lang, "btn_stop"))],
            [KeyboardButton(text=t(lang, "btn_help")), KeyboardButton(text=t(lang, "btn_cv"), web_app=WebAppInfo(url=web_url))],
        ],
        resize_keyboard=True
    )


def kb_stopped_menu(lang="ru"):
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=t(lang, "btn_restart"))]], resize_keyboard=True)


def kb_renew_search(lang):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t(lang, "btn_continue"), callback_data="renew_search")]])


def kb_vip_promo(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=vip_t(lang, "btn_buy_vip"), callback_data="buy_vip")],
        [InlineKeyboardButton(text=vip_t(lang, "btn_vip_details"), callback_data="vip_info")],
    ])


def kb_vip_buy(lang, is_vip=False):
    key = "btn_extend_vip" if is_vip else "btn_buy_vip"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=vip_t(lang, key), callback_data="buy_vip")],
    ])


def kb_admin_confirm():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Всем (все города + все каналы)", callback_data="admin_send")],
        [InlineKeyboardButton(text="🎯 По городам", callback_data="admin_cities")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="admin_cancel")],
    ])


def build_city_options(audience: dict) -> list:
    """Список городов для выбора: города пользователей + города каналов-сателлитов (даже если людей там 0)."""
    channel_by_slug = {get_city_slug(cfg.get("city", c)): cfg.get("city", c) for c, cfg in CHANNELS_MAPPING.items()}
    opts = []
    for slug, g in audience.items():
        label = "🇵🇱 Вся Польша" if slug == "all" else (channel_by_slug.get(slug) or g["label"])
        opts.append({"slug": slug, "label": label, "ids": list(g["ids"]), "channel": slug in channel_by_slug})
    for slug, city in channel_by_slug.items():
        if slug not in audience:
            opts.append({"slug": slug, "label": city, "ids": [], "channel": True})
    opts.sort(key=lambda o: (-len(o["ids"]), o["label"].lower()))
    return opts[:90]  # лимит Telegram — 100 кнопок на клавиатуру


def admin_city_targets(opts: list, sel):
    """По выбранным индексам возвращает (список user_id без дублей, список городов-каналов, список названий)."""
    chosen = [opts[i] for i in sorted(sel) if 0 <= i < len(opts)]
    users = sorted({uid for o in chosen for uid in o["ids"]})
    channels = [o["label"] for o in chosen if o["channel"]]
    return users, channels, [o["label"] for o in chosen]


def kb_admin_cities(opts: list, sel):
    rows, row = [], []
    for i, o in enumerate(opts):
        mark = "✅" if i in sel else "☐"
        tv = " 📺" if o["channel"] else ""
        row.append(InlineKeyboardButton(
            text=f"{mark} {o['label']} ({len(o['ids'])}){tv}",
            callback_data=f"adm_ct_{i}"
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    users, channels, _ = admin_city_targets(opts, sel)
    rows.append([InlineKeyboardButton(
        text=f"🚀 Отправить ({len(users)} чел. + {len(channels)} 📺)",
        callback_data="admin_send_cities"
    )])
    rows.append([
        InlineKeyboardButton(text="◀️ Назад", callback_data="admin_back"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="admin_cancel"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ==================== BROADCASTER ====================

async def run_broadcast(bot: Bot, admin_id: int, from_chat_id: int, message_id: int, users: list,
                        channels: list = None, audience_note: str = ""):
    """
    Рассылка рекламы: Сначала мгновенно публикует во всех каналах сателлитах,
    а затем плавно рассылает всем активным пользователям в ЛС с подробным отчетом админу.
    """
    sent_users, failed_users = 0, 0
    sent_channels, failed_channels = 0, 0

    # channels=None -> все каналы (как раньше); иначе только каналы указанных городов
    channel_items = [
        (c, cfg) for c, cfg in CHANNELS_MAPPING.items()
        if channels is None or cfg.get("city", c) in channels
    ]
    
    logger.info("📢 Copying broadcast post to all satellite channels...")
    for city, config in channel_items:
        try:
            channel_id = config["id"]
            thread_id = config.get("thread_id", None)
            await bot.copy_message(
                chat_id=channel_id, 
                from_chat_id=from_chat_id, 
                message_id=message_id,
                message_thread_id=thread_id
            )
            sent_channels += 1
            await asyncio.sleep(1.0)
        except Exception as e:
            logger.error(f"Failed to copy broadcast to channel {city} ({channel_id}): {e}")
            failed_channels += 1

    logger.info("👥 Sending broadcast to all active PM users...")
    for uid in users:
        try:
            await bot.copy_message(chat_id=uid, from_chat_id=from_chat_id, message_id=message_id)
            sent_users += 1
            await asyncio.sleep(0.05)
        except Exception:
            await asyncio.to_thread(db_set_user_active, uid, False)
            failed_users += 1
            
    try:
        await bot.send_message(
            admin_id,
            f"📢 <b>Рассылка успешно завершена!</b>\n"
            + (f"🎯 Города: {html.escape(audience_note)}\n" if audience_note else "")
            + "\n"
            f"<b>👥 Пользователи в ЛС:</b>\n"
            f"✅ Получили: {sent_users}\n"
            f"❌ Заблокировали: {failed_users}\n\n"
            f"<b>📺 Каналы-сателлиты:</b>\n"
            f"✅ Опубликовано: {sent_channels} из {len(channel_items)}\n"
            f"❌ Ошибки: {failed_channels}"
        )
    except Exception:
        pass


# ==================== VIP AUTOMATIC GITHUB TRIGGER ====================

async def auto_trigger_github_scraper():
    """
    Каждые 25 минут пинает GitHub через VIP API для мгновенного и точного парсинга по расписанию.
    """
    logger.info("🚀 Triggering scheduled instant scrape via GitHub API...")
    ok = await trigger_scraper_for_city("")
    if ok:
        logger.info("✅ GitHub Scraper successfully triggered via VIP API!")
    else:
        logger.warning("⚠️ Failed to trigger GitHub Scraper via API.")


# ==================== AUTOMATIC BOT DESCRIPTION UPDATE ====================

async def update_bot_description():
    """
    Раз в час обновляет описание бота (What can this bot do?) в Telegram,
    подставляя реальную статистику базы данных.
    """
    try:
        stats = await asyncio.to_thread(db_get_bot_stats)
        total = stats.get("total", 0)
        active = stats.get("active", 0)
        
        if total == 0:
            return
            
        description_text = (
            "Зачем пахать над поиском работы, чилль на диване "
            "пока твой цифровой раб пылесосит вакансии 24/7\n"
            f"👥 Всего: {total} / 🟢 Активных: {active}"
        )
        
        await bot.set_my_description(description=description_text)
        await bot.set_my_description(description=description_text, language_code="ru")
        await bot.set_my_description(description=description_text, language_code="pl")
        await bot.set_my_description(description=description_text, language_code="uk")
        
        logger.info(f"✅ Bot Description updated: {total} total / {active} active")
    except Exception as e:
        logger.error(f"Failed to update bot description: {e}")


# ==================== INITIALIZE CHANNELS ====================

def db_init_channels():
    """
    Принудительно регистрирует все каналы-сателлиты в базе данных
    как вечных и активных VIP-пользователей.
    Благодаря этому каналы никогда не уходят в заморозку,
    а парсер на Гитхабе ВСЕГДА видит и сканирует их города 24/7!
    """
    logger.info("📡 Initializing satellite channels in database...")
    for city, config in CHANNELS_MAPPING.items():
        try:
            channel_id = config["id"]
            # 1. Регистрируем канал в таблице users
            supabase.table("users").upsert(
                {"telegram_id": channel_id, "username": f"Channel_{city}", "is_active": True},
                on_conflict="telegram_id"
            ).execute()
            
            # 2. Создаем для него вечный активный фильтр (is_paused = False)
            supabase.table("user_filters").upsert(
                {
                    "telegram_id": channel_id,
                    "city": config.get("city", city),
                    "etat_full": True,
                    "etat_part": True,
                    "umowa": "any",
                    "is_paused": False,
                    "last_renewal": datetime.now(timezone.utc).isoformat()
                },
                on_conflict="telegram_id"
            ).execute()
        except Exception as e:
            logger.error(f"Failed to init channel {city} ({channel_id}): {e}")


# ==================== HANDLERS ====================

@router.message(Command("admin"), F.from_user.id == ADMIN_ID)
async def cmd_admin(m: Message, state: FSMContext):
    try:
        await state.clear()
        await state.set_state(AdminStates.waiting_for_ad)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="admin_cancel")]])
        await m.answer("👑 <b>Админ-панель:</b>\n\nОтправь мне сообщение для рассылки.", parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logger.warning(f"cmd_admin error: {e}")


@router.callback_query(F.data == "admin_cancel", F.from_user.id == ADMIN_ID)
async def admin_cancel(c: CallbackQuery, state: FSMContext):
    try:
        await state.clear()
        await c.message.edit_text("❌ Рассылка отменена.")
        await c.answer()
    except Exception as e:
        logger.warning(f"admin_cancel error: {e}")


@router.message(AdminStates.waiting_for_ad, F.from_user.id == ADMIN_ID)
async def admin_get_ad(m: Message, state: FSMContext):
    try:
        await state.update_data(ad_msg_id=m.message_id, ad_chat_id=m.chat.id)
        await state.set_state(AdminStates.confirm_ad)
        kb = kb_admin_confirm()
        await m.answer("👇 <b>Превью поста:</b>")
        await bot.copy_message(chat_id=m.chat.id, from_chat_id=m.chat.id, message_id=m.message_id)
        await m.answer("Запустить отправку?", parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        await m.answer(f"❌ Ошибка: {e}")


@router.callback_query(AdminStates.confirm_ad, F.data == "admin_send", F.from_user.id == ADMIN_ID)
async def admin_send_ad(c: CallbackQuery, state: FSMContext):
    try:
        data = await state.get_data()
        msg_id, chat_id = data.get("ad_msg_id"), data.get("ad_chat_id")
        await state.clear()
        
        users = await asyncio.to_thread(db_get_all_active_users)
        if not users:
            await c.message.answer("❌ Нет активных пользователей!")
            return
            
        await c.message.answer(f"🚀 Рассылка для <b>{len(users)}</b> пользователей запущена!", parse_mode="HTML")
        asyncio.create_task(run_broadcast(bot, ADMIN_ID, chat_id, msg_id, users))
    except Exception as e:
        await c.message.answer(f"❌ Ошибка: {e}")


@router.callback_query(AdminStates.confirm_ad, F.data == "admin_cities", F.from_user.id == ADMIN_ID)
async def admin_pick_cities(c: CallbackQuery, state: FSMContext):
    try:
        audience = await asyncio.to_thread(db_get_city_audience)
        if audience is None:
            await c.answer("❌ Не удалось загрузить города из БД", show_alert=True)
            return
        opts = build_city_options(audience)
        if not opts:
            await c.answer("Нет ни одного города с пользователями", show_alert=True)
            return
        await state.update_data(city_opts=opts, city_sel=[])
        await c.message.edit_text(
            "🎯 <b>Выбери города для рассылки</b>\n\n"
            "В скобках — сколько активных людей в городе, 📺 — есть канал-сателлит.",
            parse_mode="HTML", reply_markup=kb_admin_cities(opts, set())
        )
        await c.answer()
    except Exception as e:
        logger.warning(f"admin_pick_cities error: {e}")


@router.callback_query(AdminStates.confirm_ad, F.data.startswith("adm_ct_"), F.from_user.id == ADMIN_ID)
async def admin_toggle_city(c: CallbackQuery, state: FSMContext):
    try:
        idx = int(c.data.split("_")[-1])
        data = await state.get_data()
        opts = data.get("city_opts") or []
        sel = set(data.get("city_sel") or [])
        if not (0 <= idx < len(opts)):
            await c.answer()
            return
        sel.symmetric_difference_update({idx})
        await state.update_data(city_sel=sorted(sel))
        await c.message.edit_reply_markup(reply_markup=kb_admin_cities(opts, sel))
        await c.answer()
    except Exception as e:
        logger.warning(f"admin_toggle_city error: {e}")


@router.callback_query(AdminStates.confirm_ad, F.data == "admin_back", F.from_user.id == ADMIN_ID)
async def admin_back(c: CallbackQuery):
    try:
        await c.message.edit_text("Запустить отправку?", reply_markup=kb_admin_confirm())
        await c.answer()
    except Exception as e:
        logger.warning(f"admin_back error: {e}")


@router.callback_query(AdminStates.confirm_ad, F.data == "admin_send_cities", F.from_user.id == ADMIN_ID)
async def admin_send_to_cities(c: CallbackQuery, state: FSMContext):
    try:
        data = await state.get_data()
        opts = data.get("city_opts") or []
        sel = set(data.get("city_sel") or [])
        if not sel:
            await c.answer("Выбери хотя бы один город", show_alert=True)
            return
        users, channels, labels = admin_city_targets(opts, sel)
        if not users and not channels:
            await c.answer("В выбранных городах некому отправлять", show_alert=True)
            return

        msg_id, chat_id = data.get("ad_msg_id"), data.get("ad_chat_id")
        await state.clear()
        await c.message.edit_text(
            f"🚀 Рассылка запущена!\n\n🎯 Города: {html.escape(', '.join(labels))}\n"
            f"👥 Людей: <b>{len(users)}</b>\n📺 Каналов: <b>{len(channels)}</b>",
            parse_mode="HTML"
        )
        await c.answer()
        asyncio.create_task(run_broadcast(
            bot, ADMIN_ID, chat_id, msg_id, users,
            channels=channels, audience_note=", ".join(labels)
        ))
    except Exception as e:
        logger.warning(f"admin_send_to_cities error: {e}")
        await c.message.answer(f"❌ Ошибка: {e}")


# ==================== VIP: КОМАНДЫ И ОПЛАТА (Telegram Stars) ====================

async def grant_vip(tid, days):
    """Выдаёт/продлевает VIP и снимает паузу поиска, если она была. Возвращает дату окончания или None."""
    new_until = await asyncio.to_thread(db_activate_vip, tid, days)
    if not new_until:
        return None
    flt = await asyncio.to_thread(db_get_filter, tid)
    if flt and flt.get("is_paused"):
        await asyncio.to_thread(db_renew_search_filter, tid)
    return new_until


async def send_vip_info(tid):
    lang = await asyncio.to_thread(get_user_lang, tid)
    until = await asyncio.to_thread(db_get_vip_until, tid)
    is_vip = bool(until and until > datetime.now(timezone.utc))
    text = vip_t(lang, "vip_info")
    if is_vip:
        text = vip_t(lang, "vip_active_line", until=format_vip_date(until)) + text
    await bot.send_message(tid, text, parse_mode="HTML", reply_markup=kb_vip_buy(lang, is_vip))


@router.message(Command("vip"))
async def cmd_vip(m: Message):
    try:
        await send_vip_info(m.from_user.id)
    except Exception as e:
        logger.warning(f"cmd_vip error: {e}")


@router.callback_query(F.data == "vip_info")
async def on_vip_info(c: CallbackQuery):
    try:
        await send_vip_info(c.from_user.id)
        await c.answer()
    except Exception as e:
        logger.warning(f"on_vip_info error: {e}")


@router.callback_query(F.data == "buy_vip")
async def on_buy_vip(c: CallbackQuery):
    try:
        lang = await asyncio.to_thread(get_user_lang, c.from_user.id)
        await bot.send_invoice(
            chat_id=c.from_user.id,
            title=vip_t(lang, "vip_invoice_title"),
            description=vip_t(lang, "vip_invoice_desc"),
            payload=VIP_PAYLOAD,
            provider_token="",   # для Stars токен провайдера пустой
            currency="XTR",
            prices=[LabeledPrice(label=vip_t(lang, "vip_invoice_label"), amount=VIP_PRICE_STARS)],
        )
        await c.answer()
    except Exception as e:
        logger.warning(f"on_buy_vip error: {e}")
        await c.answer("Error. Try again later.", show_alert=True)


@router.pre_checkout_query()
async def on_pre_checkout(q: PreCheckoutQuery):
    try:
        if q.invoice_payload != VIP_PAYLOAD or q.currency != "XTR" or q.total_amount != VIP_PRICE_STARS:
            await q.answer(ok=False, error_message="Invalid invoice. Please request /vip again.")
            return
        await q.answer(ok=True)
    except Exception as e:
        logger.warning(f"on_pre_checkout error: {e}")


@router.message(F.successful_payment)
async def on_successful_payment(m: Message):
    sp = m.successful_payment
    tid = m.from_user.id
    if sp.invoice_payload != VIP_PAYLOAD:
        return
    lang = await asyncio.to_thread(get_user_lang, tid)

    new_until = await grant_vip(tid, VIP_DURATION_DAYS)
    if not new_until:
        # Деньги списаны, а VIP не записался — сообщаем админу charge_id для ручной выдачи/возврата
        logger.error(f"🚨 VIP not activated after payment: user={tid} charge={sp.telegram_payment_charge_id}")
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🚨 Оплата прошла, но VIP не активирован!\nuser: {tid}\n"
                f"charge_id: {sp.telegram_payment_charge_id}\nstars: {sp.total_amount}"
            )
        except Exception:
            pass
        await m.answer(vip_t(lang, "vip_pay_error"))
        return

    await asyncio.to_thread(db_log_vip_payment, tid, sp.telegram_payment_charge_id, sp.total_amount, new_until)
    logger.info(f"⭐ VIP activated: user={tid} until={new_until.isoformat()}")
    await m.answer(vip_t(lang, "vip_thanks", until=format_vip_date(new_until)), parse_mode="HTML")


@router.message(Command("paysupport"))
async def cmd_paysupport(m: Message):
    try:
        lang = await asyncio.to_thread(get_user_lang, m.from_user.id)
        await m.answer(vip_t(lang, "paysupport"))
    except Exception as e:
        logger.warning(f"cmd_paysupport error: {e}")


@router.message(Command("givevip"), F.from_user.id == ADMIN_ID)
async def cmd_givevip(m: Message, command: CommandObject):
    """Админ: /givevip <telegram_id> [дней] — выдать VIP вручную (владелец бота не может сам платить Stars своему боту)."""
    try:
        parts = (command.args or "").split()
        if not parts:
            await m.answer("Использование: /givevip <telegram_id> [дней]")
            return
        target = int(parts[0])
        days = int(parts[1]) if len(parts) > 1 else VIP_DURATION_DAYS
        until = await grant_vip(target, days)
        if until:
            await m.answer(f"✅ VIP для {target} до {format_vip_date(until)}")
        else:
            await m.answer("❌ Не удалось записать VIP (см. логи).")
    except ValueError:
        await m.answer("Использование: /givevip <telegram_id> [дней]")
    except Exception as e:
        logger.warning(f"cmd_givevip error: {e}")


@router.message(Command("start"))
async def cmd_start(m: Message, state: FSMContext):
    try:
        await state.clear()
        await asyncio.to_thread(db_upsert_user, m.from_user.id, m.from_user.username)
        await asyncio.to_thread(db_set_user_active, m.from_user.id, True)
        await asyncio.to_thread(db_clear_sent, m.from_user.id)
        await state.update_data(lang="ru", etat={"full": False, "part": False})
        await state.set_state(SetupStates.lang)
        await m.answer("⚙️", reply_markup=ReplyKeyboardRemove())
        await m.answer(t("ru", "welcome"), reply_markup=kb_lang())
    except Exception as e:
        logger.warning(f"cmd_start error for {m.from_user.id}: {e}")


# ПРЯМАЯ КОМАНДА ДЛЯ МОМЕНТАЛЬНОГО ПОЛУЧЕНИЯ КНОПКИ РЕЗЮМЕ
@router.message(Command("cv"))
async def cmd_cv(m: Message, state: FSMContext):
    try:
        await state.clear()
        lang = await asyncio.to_thread(get_user_lang, m.from_user.id)
        await m.answer("🟢 Кнопка конструктора обновлена внизу 👇", reply_markup=kb_active_menu(lang, tid=m.from_user.id))
    except Exception as e:
        logger.warning(f"cmd_cv error: {e}")


@router.message(Command("reset"))
async def cmd_reset(m: Message, state: FSMContext):
    try:
        await state.clear()
        lang = await asyncio.to_thread(get_user_lang, m.from_user.id)
        await asyncio.to_thread(db_delete_filter, m.from_user.id)
        await asyncio.to_thread(db_clear_sent, m.from_user.id)
        await asyncio.to_thread(db_set_user_active, m.from_user.id, True)
        await state.update_data(lang=lang, etat={"full": False, "part": False})
        await state.set_state(SetupStates.lang)
        await m.answer("⚙️", reply_markup=ReplyKeyboardRemove())
        await m.answer(t(lang, "reset_msg"), reply_markup=kb_lang())
    except Exception as e:
        logger.warning(f"cmd_reset error: {e}")


@router.message(Command("stop"))
async def cmd_stop(m: Message, state: FSMContext):
    try:
        await state.clear()
        lang = await asyncio.to_thread(get_user_lang, m.from_user.id)
        has_filter = await asyncio.to_thread(db_get_filter, m.from_user.id)
        if not has_filter:
            await m.answer(t(lang, "already_stopped"), reply_markup=kb_stopped_menu(lang))
            return
        await asyncio.to_thread(db_delete_filter, m.from_user.id)
        await asyncio.to_thread(db_set_user_active, m.from_user.id, False)
        await m.answer(t(lang, "stop_donate"), parse_mode="HTML", reply_markup=kb_stopped_menu(lang))
    except Exception as e:
        logger.warning(f"cmd_stop error: {e}")


@router.message(Command("help"))
async def cmd_help(m: Message):
    try:
        lang = await asyncio.to_thread(get_user_lang, m.from_user.id)
        await m.answer(t(lang, "help"), parse_mode="HTML")
    except Exception as e:
        logger.warning(f"cmd_help error: {e}")


@router.message(F.text.in_(ALL_BTN_RESET))
async def btn_reset(m: Message, state: FSMContext):
    await cmd_reset(m, state)


@router.message(F.text.in_(ALL_BTN_STOP))
async def btn_stop(m: Message, state: FSMContext):
    await cmd_stop(m, state)


@router.message(F.text.in_(ALL_BTN_HELP))
async def btn_help(m: Message):
    await cmd_help(m)


@router.message(F.text.in_(ALL_BTN_RESTART))
async def btn_restart(m: Message, state: FSMContext):
    await cmd_start(m, state)


@router.callback_query(SetupStates.lang, F.data.startswith("l_"))
async def on_lang(c: CallbackQuery, state: FSMContext):
    try:
        lang = c.data[2:]
        await state.update_data(lang=lang)
        await asyncio.to_thread(
            lambda: supabase.table("users").update({"language": lang}).eq("telegram_id", c.from_user.id).execute()
        )
        await state.set_state(SetupStates.city)
        await c.message.edit_text(t(lang, "choose_city"), reply_markup=kb_cities(lang))
        await c.answer()
    except Exception as e:
        logger.warning(f"on_lang error: {e}")


@router.callback_query(SetupStates.city, F.data.startswith("c_"))
async def on_city(c: CallbackQuery, state: FSMContext):
    try:
        data = await state.get_data()
        lang = data.get("lang", "ru")
        key = c.data[2:]
        if key == "all":
            city, cd = "all", t(lang, "btn_all")
        elif key in CITY_BY_KEY:
            city = cd = CITY_BY_KEY[key]
        else:
            # callback_data можно подделать — всё, чего нет в списке, игнорируем
            await c.answer()
            return
        await state.update_data(city=city, city_display=cd)
        await state.set_state(SetupStates.etat)
        sel = data.get("etat", {"full": False, "part": False})
        await c.message.edit_text(t(lang, "choose_etat"), reply_markup=kb_etat(lang, sel))
        await c.answer()
    except Exception as e:
        logger.warning(f"on_city error: {e}")


@router.callback_query(SetupStates.etat, F.data.startswith("e_"))
async def on_etat(c: CallbackQuery, state: FSMContext):
    try:
        data = await state.get_data()
        lang = data.get("lang", "ru")
        sel = data.get("etat", {"full": False, "part": False})
        action = c.data[2:]
        if action == "done":
            if not sel.get("full") and not sel.get("part"):
                sel = {"full": True, "part": True}
            await state.update_data(etat=sel)
            await state.set_state(SetupStates.umowa)
            await c.message.edit_text(t(lang, "choose_umowa"), reply_markup=kb_umowa())
            await c.answer()
            return
        if action == "full":
            sel["full"] = not sel.get("full", False)
        elif action == "part":
            sel["part"] = not sel.get("part", False)
        await state.update_data(etat=sel)
        await c.message.edit_reply_markup(reply_markup=kb_etat(lang, sel))
        await c.answer()
    except Exception as e:
        logger.warning(f"on_etat error: {e}")


@router.callback_query(SetupStates.umowa, F.data.startswith("u_"))
async def on_umowa(c: CallbackQuery, state: FSMContext):
    try:
        data = await state.get_data()
        lang = data.get("lang", "ru")
        uv = c.data[2:]
        city = data.get("city", "all")
        cd = data.get("city_display", "Вся Польша")
        sel = data.get("etat", {"full": True, "part": False})

        ep = []
        if sel.get("full"): ep.append("Pełny etat")
        if sel.get("part"): ep.append("Niepełny etat")
        ed = ", ".join(ep) if ep else "Pełny etat"
        ud = next((n for n, v in UMOWY if v == uv), uv)

        await asyncio.to_thread(db_upsert_filter, c.from_user.id, city, sel.get("full", True), sel.get("part", False), uv)
        await state.clear()
        uf = {"umowa": uv, "etat_full": sel.get("full", True), "etat_part": sel.get("part", False)}

        await c.message.edit_text(t(lang, "saved", city=cd, etat=ed, umowa=ud))
        await c.answer()

        await bot.send_message(c.from_user.id, t(lang, "menu_active"), reply_markup=kb_active_menu(lang, tid=c.from_user.id))
        await send_promo(c.from_user.id, lang)
        await asyncio.sleep(1)

        jobs = await asyncio.to_thread(db_get_jobs_for_city, city, 150, 24)

        if not jobs and city != "all":
            await bot.send_message(c.from_user.id, t(lang, "loading_city"))
            ok = await trigger_scraper_for_city(city)
            if ok:
                jobs = await wait_for_city_jobs(city)

        is_vip = await asyncio.to_thread(db_is_vip, c.from_user.id)
        await send_jobs_to_user(c.from_user.id, jobs, user_filter=uf, limit=8, is_initial=True, is_vip=is_vip)
    except Exception as e:
        logger.warning(f"on_umowa error: {e}")


@router.callback_query(F.data == "renew_search")
async def on_renew_search(c: CallbackQuery):
    try:
        tid = c.from_user.id
        lang = await asyncio.to_thread(get_user_lang, tid)
        ok = await asyncio.to_thread(db_renew_search_filter, tid)
        if ok:
            await c.message.edit_text(t(lang, "search_renewed"), parse_mode="HTML")
        else:
            await c.answer("Error. Try again.", show_alert=True)
        await c.answer()
    except Exception as e:
        logger.warning(f"on_renew_search error: {e}")


# ==================== SCHEDULER (НЕБЛОКИРУЮЩИЙ) ====================

async def scheduled_check():
    started = datetime.now(timezone.utc)
    logger.info("⏰ Check started")

    try:
        filters = await asyncio.to_thread(db_get_active_filters)
        logger.info(f"👥 Active filters: {len(filters)}")

        if not filters:
            logger.info("No active filters found.")
            await post_jobs_to_channels()
            return

        now = datetime.now(timezone.utc)
        active_filters = []

        # VIP-пользователи: без 3-дневной паузы + получают GoWork/Infopraca
        vip_ids = await asyncio.to_thread(db_get_active_vip_ids)
        vip_lookup_ok = vip_ids is not None
        if vip_ids is None:
            vip_ids = set()
            logger.warning("⚠️ VIP lookup failed: пауза никого не трогаем в этом цикле, шлём только бесплатные источники")

        for f in filters:
            tid = f["telegram_id"]
            
            # ИСКЛЮЧАЕМ ГРУППЫ И КАНАЛЫ ИЗ ОБЩЕЙ РАССЫЛКИ ЛЮДЯМ (они шлются только через автопостинг)
            if tid < 0:
                continue

            last_renewal_str = f.get("last_renewal")

            if last_renewal_str and tid > 0 and vip_lookup_ok and tid not in vip_ids:
                try:
                    last_renewal = datetime.fromisoformat(
                        last_renewal_str.replace("Z", "+00:00")
                    )
                    if (now - last_renewal).total_seconds() > 259200:
                        await asyncio.to_thread(db_pause_search_filter, tid)
                        lang = await asyncio.to_thread(get_user_lang, tid)
                        try:
                            await bot.send_message(
                                tid,
                                t(lang, "search_paused"),
                                parse_mode="HTML",
                                reply_markup=kb_renew_search(lang),
                            )
                            logger.info(
                                f"⏸ Paused user {tid} due to 3-day inactivity."
                            )
                        except TelegramForbiddenError:
                            await asyncio.to_thread(db_set_user_active, tid, False)
                        except Exception as e:
                            logger.warning(f"pause notification error for {tid}: {e}")
                        continue
                except Exception as e:
                    logger.error(f"Error parsing last_renewal for {tid}: {e}")

            active_filters.append(f)

        if not active_filters:
            logger.info("No filters left after renewal check.")
            await post_jobs_to_channels()
            return

        cities = list({f.get("city", "all") for f in active_filters})
        logger.info(f"🏙 Loading jobs for {len(cities)} cities: {cities}")

        db_semaphore = asyncio.Semaphore(3)

        async def fetch_jobs_safe(city):
            async with db_semaphore:
                return await asyncio.to_thread(db_get_jobs_for_city, city, 100, 24)

        city_results = await asyncio.gather(
            *(fetch_jobs_safe(city) for city in cities),
            return_exceptions=True,
        )

        city_jobs = {}
        for city, result in zip(cities, city_results):
            if isinstance(result, Exception):
                logger.error(f"❌ Failed loading jobs for {city}: {result}")
                city_jobs[city] = []
            else:
                city_jobs[city] = result or []
                logger.info(f"📦 {city}: {len(city_jobs[city])} jobs")

        semaphore = asyncio.Semaphore(5)

        async def process_user(f):
            tid = f["telegram_id"]
            city = f.get("city", "all")
            jobs = city_jobs.get(city, [])
            uf = {
                "umowa": f.get("umowa", "any"),
                "etat_full": f.get("etat_full", True),
                "etat_part": f.get("etat_part", False),
            }

            if not jobs:
                logger.info(f"👤 {tid}: no fresh jobs for {city}")
                return 0

            user_renewal_time = parse_iso_datetime(f.get("last_renewal"))
            
            fresh_jobs = []
            for j in jobs:
                job_created_time = parse_iso_datetime(j.get("created_at"))
                if job_created_time > user_renewal_time:
                    fresh_jobs.append(j)

            if not fresh_jobs:
                logger.info(f"👤 {tid}: no NEW jobs since subscription start.")
                return 0

            # ЛИМИТ: 5 вакансий за цикл для каналов (не спамить!), 15 для юзеров в ЛС
            user_limit = 5 if tid < 0 else 15

            async with semaphore:
                try:
                    return await send_jobs_to_user(
                        tid, fresh_jobs, user_filter=uf, limit=user_limit,
                        is_vip=(tid in vip_ids), olx_cap=olx_cap_for_city(city)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.exception(f"❌ User {tid} processing error: {e}")
                    return 0

        results = await asyncio.gather(
            *(process_user(f) for f in active_filters),
            return_exceptions=True,
        )

        total_sent = 0
        for result in results:
            if isinstance(result, int):
                total_sent += result
            elif isinstance(result, Exception):
                logger.error(f"User task failed: {result}")

        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        logger.info(
            f"✅ Done: users={len(active_filters)}, cities={len(cities)}, "
            f"sent={total_sent}, duration={elapsed:.1f}s"
        )
        
        # ЗАПУСК АВТОПОСТИНГА В КАНАЛЫ (он больше не плодит дубли благодаря Foreign Key!)
        await post_jobs_to_channels()

    except asyncio.CancelledError:
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        logger.warning(
            f"🛑 Scheduled check cancelled after {elapsed:.1f}s "
            "(service is shutting down/restarting)"
        )
        raise
    except Exception as e:
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        logger.exception(
            f"❌ scheduled_check crashed after {elapsed:.1f}s: {e}"
        )


# ==================== АВТОМАТИЧЕСКАЯ ОЧИСТКА БАЗЫ ДАННЫХ И ИСТОРИИ ОТПРАВКИ ====================

# Сколько дней хранить вакансии каждого источника (ключ — нормализованное название: нижний регистр, только a-z0-9,
# совпадение по вхождению, как у хэштегов). Всё, чего тут нет, чистится через CLEANUP_DEFAULT_DAYS.
# Зачем держать дольше: скрапер видит объявление, пока оно живо на сайте. Если мы удалили его из БД раньше,
# чем оно исчезло с сайта — скрапер добавит его заново как «новое» и юзеры получат дубль.
# У Lento и RocketJobs вакансии живут долго и выходят редко, поэтому им нужен длинный срок.
CLEANUP_DEFAULT_DAYS = 3
CLEANUP_DAYS_BY_SOURCE = {
    "rocketjobs": 30,
    "lento": 30,
}

def cleanup_days_for(source) -> int:
    key = re.sub(r"[^a-z0-9]", "", str(source or "").lower())
    for needle, days in CLEANUP_DAYS_BY_SOURCE.items():
        if needle in key:
            return days
    return CLEANUP_DEFAULT_DAYS


async def db_cleanup_database():
    """
    Ежедневная асинхронная очистка базы данных Supabase от устаревших вакансий и логов истории отправки.
    Срок хранения зависит от источника (см. CLEANUP_DAYS_BY_SOURCE):
    - обычные вакансии (OLX, Praca.pl и др.) — CLEANUP_DEFAULT_DAYS (3 дня);
    - RocketJobs и Lento — 30 дней, чтобы не получать дубли, пока объявление ещё висит на сайте.
    """
    logger.info("🗑 Запуск планировщика очистки базы данных от устаревших данных...")
    try:
        now = datetime.now(timezone.utc)
        min_days = min([CLEANUP_DEFAULT_DAYS, *CLEANUP_DAYS_BY_SOURCE.values()])
        cutoff_min = (now - timedelta(days=min_days)).isoformat()

        # Забираем всё, что старше минимального срока, и решаем по каждому источнику в Python:
        # так срок можно менять в одном словаре и не важно, как именно записан source в БД ("Lento" / "Lento.pl").
        offset = 0
        page_size = 1000
        total_old_ids = []
        while True:
            r = await asyncio.to_thread(
                lambda: supabase.table("jobs")
                .select("id, source, created_at")
                .lt("created_at", cutoff_min)
                .range(offset, offset + page_size - 1)
                .execute()
            )
            if not r or not r.data:
                break
            for row in r.data:
                try:
                    created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                except Exception:
                    continue
                if created < now - timedelta(days=cleanup_days_for(row.get("source"))):
                    total_old_ids.append(row["id"])
            if len(r.data) < page_size:
                break
            offset += page_size

        if total_old_ids:
            logger.info(f"🗑 Найдено {len(total_old_ids)} устаревших вакансий для полной очистки.")
            
            # 1. Очищаем логи отправки (sent_jobs) пакетами по 100
            for i in range(0, len(total_old_ids), 100):
                batch = total_old_ids[i:i+100]
                await asyncio.to_thread(
                    lambda: supabase.table("sent_jobs")
                    .delete()
                    .in_("job_id", batch)
                    .execute()
                )
            logger.info("✅ Устаревшая история отправки (sent_jobs) успешно очищена.")

            # 2. Удаляем сами вакансии из таблицы jobs пакетами по 100
            for i in range(0, len(total_old_ids), 100):
                batch = total_old_ids[i:i+100]
                await asyncio.to_thread(
                    lambda: supabase.table("jobs")
                    .delete()
                    .in_("id", batch)
                    .execute()
                )
            logger.info("✅ Устаревшие вакансии успешно удалены из таблицы jobs.")
        else:
            logger.info("✅ База данных чиста. Нет устаревших вакансий для удаления.")

    except Exception as e:
        logger.error(f"❌ Ошибка во время выполнения db_cleanup_database: {e}")


# ==================== MAIN ====================

async def main():
    logger.info("🚀 Bot starting...")

    global BOT_USERNAME
    try:
        me = await bot.get_me()
        BOT_USERNAME = me.username
        logger.info(f"🤖 Bot username resolved: @{BOT_USERNAME}")
    except Exception as e:
        logger.warning(f"Failed to resolve bot username (lead-form button will be skipped): {e}")
    logger.info(
        f"📝 Lead button config: username={BOT_USERNAME!r}, app={LEAD_APP_SHORT_NAME!r}, "
        f"every={LEAD_EVERY_N}, test_url={build_lead_app_url(1)}"
    )

    await start_web_server()

    try:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=20))
        logger.info("⚙️ Thread pool executor limited to 20 workers for Render stability.")
    except Exception as e:
        logger.warning(f"Failed to set custom thread pool executor: {e}")

    # Принудительная разовая инициализация каналов сателлитов в БД на старте!
    logger.info("📡 Running startup channel synchronization...")
    await asyncio.to_thread(db_init_channels)

    s = AsyncIOScheduler(timezone="UTC")
    
    # 1. Рассылка юзерам и каналам каждые 15 минут
    s.add_job(
        scheduled_check,
        "interval",
        minutes=15,
        id="check",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=10),
    )
    
    # 2. VIP запуск парсера на GitHub каждые 25 минут
    s.add_job(
        auto_trigger_github_scraper,
        "interval",
        minutes=25,
        id="github_scraper",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=20),
    )
    
    # 3. Автоматическое обновление описания бота раз в час
    s.add_job(
        update_bot_description,
        "interval",
        hours=1,
        id="update_description",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=15),
    )

    # 4. ЕЖЕДНЕВНАЯ автоматическая очистка базы данных от старья в 03:00 по UTC
    s.add_job(
        db_cleanup_database,
        "cron",
        hour=3,
        minute=0,
        id="database_cleanup",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
    )
    
    s.start()

    logger.info("⏰ Scheduler started: first check in 10s, VIP scraper trigger in 20s, db cleanup daily at 03:00 UTC")

    try:
        await dp.start_polling(bot)
    finally:
        logger.info("🛑 Shutting down scheduler...")
        try:
            s.shutdown(wait=False)
        except Exception as e:
            logger.warning(f"Scheduler shutdown error: {e}")
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
