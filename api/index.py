

import os
import time
from urllib.parse import quote, unquote, urlparse
from bs4 import BeautifulSoup
from flask import Flask, jsonify, request
import requests
import json
import re

# استيراد محرك التخفي وانتحال بصمة TLS/JA3 مع Fallback لمكتبة requests
try:
    from curl_cffi import requests as stealth_requests
    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False

# ==============================================================================
# 🛠️ إعدادات التطبيق والسيرفر الرئيسي (Vercel Entrypoint)
# ==============================================================================

app = Flask(__name__)

# تأمين المفاتيح عبر متغيرات البيئة في Vercel مع الإبقاء على القيم الافتراضية كاحتياط
TMDB_API_KEY = os.environ.get('TMDB_API_KEY', '65687d1e167bc35f38ee0c88c3a37b74')
TMDB_BASE_URL = 'https://api.themoviedb.org/3'

# ==============================================================================
# ⚡ Upstash Redis Configuration
# ==============================================================================

UPSTASH_REDIS_REST_URL = os.environ.get('UPSTASH_REDIS_REST_URL', 'https://immortal-redfish-188577.upstash.io')
UPSTASH_REDIS_REST_TOKEN = os.environ.get('UPSTASH_REDIS_REST_TOKEN', 'gQAAAAAAAuChAAIgcDI2MGIzYmQwZTdhYTQ0Y2MxYjFmZTU1YjU2ZGMyNGI0Mw')
CACHE_TTL_SECONDS = 6 * 3600  # 6 ساعات صلاحية الكاش


def get_cached(key):
    """استرجاع النتيجة من Upstash Redis عبر REST API."""
    if not UPSTASH_REDIS_REST_URL or "YOUR-DATABASE" in UPSTASH_REDIS_REST_URL:
        return None
    try:
        headers = {"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"}
        payload = ["GET", key]
        res = requests.post(UPSTASH_REDIS_REST_URL, json=payload, headers=headers, timeout=3)
        if res.status_code == 200:
            raw_data = res.json().get("result")
            if raw_data:
                return json.loads(raw_data)
    except Exception as e:
        print(f"⚠️ Upstash Redis GET Error: {e}")
    return None


def set_cached(key, data, ttl=CACHE_TTL_SECONDS):
    """حفظ النتيجة في Upstash Redis مع تحديد زمن الصلاحية TTL."""
    if not UPSTASH_REDIS_REST_URL or "YOUR-DATABASE" in UPSTASH_REDIS_REST_URL:
        return
    try:
        headers = {"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"}
        payload = ["SET", key, json.dumps(data), "EX", ttl]
        requests.post(UPSTASH_REDIS_REST_URL, json=payload, headers=headers, timeout=3)
    except Exception as e:
        print(f"⚠️ Upstash Redis SET Error: {e}")


TMDB_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
    ),
    'Accept': 'application/json',
}

# ==============================================================================
# 🛡️ v13.6 — TMDB Hardened Fetch: إعادة محاولة واحدة محترمة على 429/5xx
# ==============================================================================
# السبب: دوال Vercel تخرج من IPs مشتركة، وCDN لدى TMDB يفرض ~50 طلب/ث و20
# اتصالاً لكل IP. في الذروة تُرفض الطلبات لحظياً بـ429 — إعادة محاولة واحدة
# (بسقف انتظار 1.5 ث حتراماً لـ Retry-After) تقلب معظم حالات الفشل، بينما
# بلاها كانت الصفحات 2+ من الكتالوج "تنتهي" عند أول 429 ويوقف التطبيق
# التمرير نهائياً.

TMDB_RETRY_MAX_WAIT = 1.5  # ثانية — سقف انتظار Retry-After (يحمي زمن البرودة)


def tmdb_get(url, params=None, timeout=4):
    """طلب TMDB مع إعادة محاولة واحدة ذكية عند 429/5xx. يرجع response أو None."""
    try:
        res = requests.get(url, params=params, headers=TMDB_HEADERS, timeout=timeout)
    except Exception as e:
        print(f"⚠️ TMDB request error ({url}): {e}")
        return None

    if res.status_code == 429 or res.status_code >= 500:
        wait = TMDB_RETRY_MAX_WAIT
        try:
            ra = float(res.headers.get('Retry-After', '0') or 0)
            wait = max(0.2, min(ra, TMDB_RETRY_MAX_WAIT))
        except (ValueError, TypeError):
            pass
        time.sleep(wait)
        try:
            res = requests.get(url, params=params, headers=TMDB_HEADERS, timeout=timeout)
        except Exception as e:
            print(f"⚠️ TMDB retry error: {e}")
            return None
    return res

# v12.2.7: Larroza's old domain redirects through 9 hops to llaroza.click.
# Direct domain avoids the redirect chain.
LARROZA_BASE_DOMAIN = 'https://laroza1.online'
EGYBEST_BASE_DOMAIN = 'https://www.egybest.co.in'


# ==============================================================================
# 🎯 محرك التدقيق والتطابق الصارم (Strict Matching Engine)
# ==============================================================================

def clean_query_term(text):
    """تنظيف استعلام البحث من الرموز الخاصة التي تعطل محركات بحث المواقع."""
    if not text:
        return ""
    cleaned = re.sub(r'[:\-_.,?!()\[\]/\\+*&^%$#@~`"\']', ' ', str(text))
    return ' '.join(cleaned.split()).strip()


# ==============================================================================
# v3.1.47 — لغة محتوى السينما (توجيه المالك: لغة المحتوى تتبع لغة التطبيق)
# التطبيق يرسل lang=en-US عندما يكون بالإنجليزية وlang=ar-SA عندما يكون
# بالعربية؛ الغياب أو أي قيمة أخرى → ar-SA (السلوك الأصلي حرفياً).
# ==============================================================================

def normalize_lang(raw):
    """en / en-US / en-GB → en-US؛ أي شيء آخر (أو غياب) → ar-SA."""
    if raw and str(raw).strip().lower().startswith('en'):
        return 'en-US'
    return 'ar-SA'


def is_en(lang):
    return lang == 'en-US'


# v3.1.47 — أسماء الأقسام المعروفة بالإنجليزية (نفس مفاتيح الأقسام؛
# العربية تبقى عناوين السيرفر الحرفية).
EN_SECTION_TITLES = {
    'trending_movies': 'Popular Movies',
    'trending_tv': 'Popular Series',
    'top_rated_movies': 'Top Rated Movies',
    'action_movies': 'Action & Thriller',
    'family_animation': 'Family & Animation',
    'kdrama_series': 'K-Drama Series',
}

# v3.1.47 — بطاقات الوسوم (التصنيف المصغّر على البطاقة) بلغة الطلب.
def section_tag(ar_tag, lang):
    """وسم البطاقة بلغة المحتوى (⭐ الأعلى تقييماً → ⭐ Top Rated …)."""
    if not is_en(lang):
        return ar_tag
    return {
        '⭐ الأعلى تقييماً': '⭐ Top Rated',
        '💥 أكشن': '💥 Action',
        '🍿 عائلي': '🍿 Family',
        '🌟 كوري': '🌟 Korean',
    }.get(ar_tag, ar_tag)


# ==============================================================================
# 🥷 التقنية 2: محرك انتحال بصمة المتصفح (TLS / JA3 Spoofing)
# ==============================================================================

def stealth_fetch(url, referer=None):
    """طلب فائق التخفي يطابق بصمة Google Chrome 124 الثنائية لتجاوز جدران الحماية."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
        "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1"
    }
    if referer:
        headers["Referer"] = referer

    if HAS_CURL_CFFI:
        return stealth_requests.get(
            url,
            headers=headers,
            impersonate="chrome124",
            timeout=8,
            allow_redirects=True
        )
    return requests.get(url, headers=headers, timeout=8, allow_redirects=True)


# ==============================================================================
# 🏦 التقنية 4: مستودع الجلسات السحابي المشترك (Shared Session Vault)
# ==============================================================================

def get_vault_session(site_key, target_url):
    """استرجاع هوية جلسة صالحة ومفحوصة من Redis، أو تجديدها آلياً دون حظر."""
    cache_key = f"vault:session:{site_key}"
    cached_session = get_cached(cache_key)
    if cached_session:
        return cached_session

    try:
        res = stealth_fetch(target_url)
        if res.status_code in [200, 301, 302]:
            cookies_dict = res.cookies.get_dict() if hasattr(res.cookies, "get_dict") else dict(res.cookies)
            cookie_parts = [f"{k}={v}" for k, v in cookies_dict.items()]
            cookie_header = "; ".join(cookie_parts)

            vault_data = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Cookie": cookie_header,
                "Referer": f"{target_url.rstrip('/')}/"
            }

            # v13.6: 45 دقيقة بدل ساعتين — جلسة ميتة كانت تعطّل الكشط
            # على أجهزة كل المستخدمين حتى ساعتين كاملتين.
            set_cached(cache_key, vault_data, ttl=45 * 60)
            return vault_data
    except Exception as e:
        print(f"⚠️ Vault Session Error for {site_key}: {e}")

    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": f"{target_url.rstrip('/')}/"
    }


# ==============================================================================
# 1. اكتشاف دومين أكوام ومساعدات التنسيق
# ==============================================================================

def get_active_akwam_domain():
    try:
        res = requests.get(
            'https://ak.sv/',
            headers=TMDB_HEADERS,
            timeout=3,
            allow_redirects=True,
        )
        parsed = urlparse(res.url)
        if 'expireddomains' not in parsed.netloc.lower() and parsed.netloc:
            return f'{parsed.scheme}://{parsed.netloc}'
    except Exception:
        pass
    return 'https://ak.sv'


AKWAM_BASE_DOMAIN = get_active_akwam_domain()


def format_poster(poster_path):
    return f'https://image.tmdb.org/t/p/w780{poster_path}' if poster_path else ''


def format_backdrop(backdrop_path):
    return f'https://image.tmdb.org/t/p/w1280{backdrop_path}' if backdrop_path else ''


def format_profile(profile_path):
    return f'https://image.tmdb.org/t/p/w185{profile_path}' if profile_path else ''


def resolve_tmdb_tv_id(candidate_id, title=None, orig_title=None, lang='ar-SA'):
    """استخراج أو البحث عن معرّف المسلسل الرقمي في TMDB بدقة عالية."""
    if candidate_id and str(candidate_id).strip().isdigit():
        return str(candidate_id).strip()

    search_queries = [orig_title, title]
    for q in search_queries:
        if not q:
            continue
        try:
            cleaned = clean_query_term(q)
            s_url = f'{TMDB_BASE_URL}/search/tv?api_key={TMDB_API_KEY}&query={quote(cleaned)}&language={normalize_lang(lang)}'
            s_res = requests.get(s_url, headers=TMDB_HEADERS, timeout=3.5)
            if s_res.status_code == 200:
                results = s_res.json().get('results', [])
                if results:
                    return str(results[0].get('id'))
        except Exception as e:
            print(f"⚠️ Search TMDB TV ID Error for '{q}': {e}")
    return None


def fetch_tmdb_series_meta(clean_tmdb_id, lang='ar-SA'):
    """جلب القصة والممثلين بالصور والمسلسلات المشابهة من TMDB."""
    if not clean_tmdb_id:
        return "", [], []

    try:
        t_url = f'{TMDB_BASE_URL}/tv/{clean_tmdb_id}?api_key={TMDB_API_KEY}&language={normalize_lang(lang)}&append_to_response=credits,similar'
        res = requests.get(t_url, headers=TMDB_HEADERS, timeout=3.5)
        if res.status_code != 200:
            return "", [], []

        data = res.json()
        overview = data.get('overview', '')
        cast = [
            {
                'name': c.get('name', ''),
                'character': c.get('character', ''),
                'profile': format_profile(c.get('profile_path')),
            }
            for c in data.get('credits', {}).get('cast', [])[:10]
        ]
        similar = [
            {
                'id': str(s.get('id', '')),
                'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(s.get('original_name') or s.get('name', '')))}",
                'title': s.get('name') or s.get('original_name', ''),
                'original_title': s.get('original_name', ''),
                'poster': format_poster(s.get('poster_path')),
                'backdrop': format_backdrop(s.get('backdrop_path') or s.get('poster_path')),
                'rating': round(s.get('vote_average', 0), 1),
                'tags': ['TMDB', str(s.get('first_air_date', ''))[:4] if s.get('first_air_date') else ''],
                'type': 'tv',
            }
            for s in data.get('similar', {}).get('results', [])[:10]
            if s.get('poster_path')
        ]
        return overview, cast, similar
    except Exception as e:
        print(f"⚠️ Fetch TMDB Series Meta Error: {e}")
        return "", [], []


# ==============================================================================
# 2. مسارات التشخيص والإعدادات
# ==============================================================================

@app.route('/', methods=['GET'])
def index():
    return jsonify({
        'status': 'online',
        'mode': 'Tiered Architecture (Phase 1) — TMDB-only metadata + Android-side scraping (v13.6: hardened cache + retry ladder + arabic rows fix)',
        'tls_impersonate': 'Chrome 124 (Active)' if HAS_CURL_CFFI else 'Standard Requests',
        'active_domains': {
            'akwam': AKWAM_BASE_DOMAIN,
            'larroza': LARROZA_BASE_DOMAIN,
            'egybest': EGYBEST_BASE_DOMAIN,
        },
        'version': '13.6.0-HardenedCache',
    })


@app.route('/api/test-redis', methods=['GET'])
def test_redis_debug():
    try:
        headers = {"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"}
        set_res = requests.post(
            UPSTASH_REDIS_REST_URL,
            json=["SET", "debug_test_key", "hello_redis", "EX", 60],
            headers=headers,
            timeout=3
        )
        get_res = requests.post(
            UPSTASH_REDIS_REST_URL,
            json=["GET", "debug_test_key"],
            headers=headers,
            timeout=3
        )
        return jsonify({
            "target_url": UPSTASH_REDIS_REST_URL,
            "set_status_code": set_res.status_code,
            "get_status_code": get_res.status_code,
            "connection_successful": (set_res.status_code == 200 and get_res.status_code == 200)
        })
    except Exception as e:
        return jsonify({"status": "error", "exception_message": str(e)}), 500


@app.route('/api/config', methods=['GET'])
def get_config():
    akwam_headers = get_vault_session("akwam", AKWAM_BASE_DOMAIN)
    larroza_headers = get_vault_session("larroza", LARROZA_BASE_DOMAIN)
    moviz_headers = get_vault_session("moviz", "https://moviz-time.cfd")
    qfilm_headers = get_vault_session("qfilm", "https://a.qfilm.tv")
    egybest_headers = get_vault_session("egybest", EGYBEST_BASE_DOMAIN)

    return jsonify({
        'status': 'success',
        'version': '13.6.0-HardenedCache',
        'providers': [
            {
                'name': 'akwam',
                'domain': AKWAM_BASE_DOMAIN,
                'search_path': '/search?q={query}',
                'catalog_path': '/movies?page={page}&section={section}',
                'series_catalog_path': '/series?page={page}&section={section}',
                'card_selector': 'div.entry-box',
                'movie_selector': 'a[href*=/movie/]',
                'series_selector': 'a[href*=/series/]',
                'ep_selector': 'a[href*=/episode/]',
                'watch_selector': 'a[href*=/watch/], a.link-btn',
                'link_regex': r'https?://[^\s"\'<>]+\.(?:mp4)[^\s"\'<>]*',
                'requires_unpack': False,
                'active_headers': akwam_headers,
                # v13.1: Server-controllable extraction fields
                'card_url_selector': 'a[href]',
                'card_title_selector': 'img[alt]',
                'card_poster_selector': 'img',
                'card_poster_attr': 'data-src',
                'match_threshold': 0.65,
                'extractor_script': r"""
                    (function() {
                        var match = __HTML__.match(/https?:\/\/[^\s"'<>]+\.(?:mp4)[^\s"'<>]*/i);
                        if (match) {
                            return {
                                url: match[0],
                                referer: __PAGE_URL__,
                                quality: '1080p FHD'
                            };
                        }
                        return null;
                    })();
                """
            },
            {
                'name': 'larroza',
                'domain': LARROZA_BASE_DOMAIN,
                'search_path': '/search.php?keywords={query}',
                'catalog_path': '/newvideos1.php?page={page}',
                'series_catalog_path': '/moslslat4.php?page={page}',
                'card_selector': 'a[href*=video.php]',
                'iframe_selector': 'iframe',
                'link_regex': r'https?://[^\s"\'<>]+\.(?:m3u8|mp4)[^\s"\'<>]*',
                'requires_unpack': True,
                'active_headers': larroza_headers,
                # v13.1: Server-controllable extraction fields
                'card_url_selector': 'a[href]',
                'card_title_selector': 'img[alt]',
                'card_poster_selector': 'img',
                'card_poster_attr': 'data-echo',
                'match_threshold': 0.55,
                'extractor_script': r"""
                    (function() {
                        var match = __HTML__.match(/https?:\/\/[^\s"'<>]+\.(?:m3u8|mp4)[^\s"'<>]*/i);
                        if (match) {
                            return {
                                url: match[0],
                                referer: __PAGE_URL__,
                                quality: match[0].indexOf('.m3u8') !== -1 ? 'HLS' : '1080p'
                            };
                        }
                        return null;
                    })();
                """
            },
            {
                'name': 'egybest',
                'domain': EGYBEST_BASE_DOMAIN,
                'search_path': '/search/{query}',
                'card_selector': 'mtdb',
                'link_regex': r'https?://[^\s"\'<>]+\.(?:m3u8|mp4)[^\s"\'<>]*',
                'requires_unpack': True,
                'ajax_required': False,
                'mtdb_mode': True,
                'match_threshold': 0.65,
                'active_headers': egybest_headers,
            },
            {
                # v12.3: Moviz-Time re-enabled with requires_webview=true.
                # FirePlayer JS generates the stream URL at runtime via vhash.
                # We load the iframe page in a hidden WebView, let FirePlayer
                # + JWPlayer initialize naturally, and intercept the actual
                # m3u8 URL via shouldInterceptRequest. This is the universal
                # approach for ANY JS-driven player framework.
                'name': 'moviz-time',
                'domain': 'https://moviz-time.cfd',
                'search_path': '/?s={query}',
                'card_selector': 'article.pinbox .thumb a, h2.title-2 a, h3.title-2 a, article.pinbox a[href]',
                'iframe_selector': 'iframe, iframe[data-src], [data-src], [data-url], [data-link]',
                'link_regex': r'https?://[^\s"\'<>]+\.(?:m3u8|mp4|txt)[^\s"\'<>]*',
                'requires_unpack': False,
                'ajax_required': False,
                'requires_webview': True,  # ← v12.3: uses JsStreamExtractor
                'series_selector': 'article.pinbox a[href]',
                'active_headers': moviz_headers,
                'extractor_script': r"""
                    (function() {
                        var match = __HTML__.match(/https?:\/\/[^\s"'<>]+\.(?:m3u8|mp4|txt)[^\s"'<>]*/i);
                        if (match) {
                            return {
                                url: match[0],
                                referer: __PAGE_URL__,
                                quality: 'Auto'
                            };
                        }
                        return null;
                    })();
                """
            },
            {
                'name': 'qfilm',
                'domain': 'https://a.qfilm.tv',
                'search_path': '/search.php?keywords={query}',
                'catalog_path': '/browse.php?page={page}',
                'series_catalog_path': '/moslslat.php?page={page}',
                'card_selector': 'ul.pm-ul-browse-videos a[href*="watch.php"], .pm-li-video a[href*="watch.php"], .pm-video-thumb a[href*="watch.php"], .pm-search-results a[href*="watch.php"]',
                'movie_selector': 'ul.pm-ul-browse-videos a[href*="watch.php"], .pm-li-video a[href*="watch.php"], .pm-video-thumb a[href*="watch.php"]',
                'series_selector': 'a[href*="series.php"], a[href*="watch.php"]',
                # v13.1: Server-controllable extraction fields
                'card_url_selector': 'a[href]',
                'card_title_selector': 'h3.caption, img[alt]',
                'card_poster_selector': 'img',
                'card_poster_attr': 'data-echo',
                'match_threshold': 0.55,
                # v12.2.7: QFilm iframe_selector updated to include option[value]
                'iframe_selector': 'iframe, option[value]',
                'link_regex': r'https?://[^\s"\'<>]+\.(?:m3u8|mp4)[^\s"\'<>]*',
                'ajax_required': True,
                'requires_unpack': False,
                'active_headers': qfilm_headers,
                'extractor_script': r"""
                    (function() {
                        var match = __HTML__.match(/https?:\/\/[^\s"'<>]+\.(?:m3u8|mp4)[^\s"'<>]*/i);
                        if (match) {
                            return {
                                url: match[0],
                                referer: __PAGE_URL__,
                                quality: 'HD'
                            };
                        }
                        return null;
                    })();
                """
            },
        ],

        # ======================================================================
        # v13.4 — GLOBAL STREAM PROVIDERS (إعدادات فقط — لا كشط على السيرفر)
        # ======================================================================
        # معمارية Tiered: التطبيق يستخرج الروابط محلياً على جهاز المستخدم؛
        # السيرفر يسلمه «وصفة» كل مزود عالمي فقط (روابط API + ترويسات + رتبة).
        # التحكم ديناميكي بالكامل من هنا دون تحديث APK: تعطيل مزود، تعديل
        # رتبة، تدوير نطاق، أو إضافة مزود جديد بنفس النمط.
        #
        # ⚠️ قاعدة CDN حاسمة (شُخّصت 2026-11-16): روابط فيديو Vidlink
        #    (bcdn.hakunaymatata.com) تحظر UA المتصفحات (428/429) وتحظر
        #    Referer مطلقاً — لذا headers التشغيل = UA مشغّل فقط وبلا Referer.
        #
        # v13.4 — حقول المحرك العام (GlobalStreamEngine v2 في التطبيق v3.1.66):
        #   parser:        'vidlink'  → {stream:{qualities:{...},captions:[...]}}
        #                  'sources'  → {sources:[{url,quality,subtitles?}]}
        #                  'vixsrc'   → {src:"/..."} ثم صفحة token+url
        #   playback_mode: 'direct'   → الروابط تلعب خاماً بترويساتها كما هي
        #                  'proxy'    → عبر HlsProxy المحلي (Referer/Origin/UA
        #                               يُحقن على كل مقطع — لمزودي m3u8)
        #   decrypt_api:   باب فك التشفير في enc-dec (POST {text,id,seed})
        #                  للروابط المشفرة (عائلة Videasy) — يبقى التشفير
        #                  مسؤولية enc-dec لا التطبيق.
        #   extra_movie_apis / extra_tv_apis: مسارات سيرفرات إضافية لنفس
        #                  المزود تُدمج نتائجها (Videasy: cdn+lamovie+meine).
        #   المتغيرات المتاحة في القوالب: {tmdb} {enc} {seed} {title} {year}
        #                  {imdb} {season} {episode}
        'stream_providers': [
            {
                'name': 'vidlink_web',
                'label': 'Vidlink HD',
                'rank': 1,
                'enabled': True,
                'kind': 'tmdb_embed',
                'parser': 'webview_embed',
                'playback_mode': 'proxy',
                'enc_api': '',
                'movie_api': 'https://vidlink.pro/movie/{tmdb}?autoplay=true',
                'tv_api': 'https://vidlink.pro/tv/{tmdb}/{season}/{episode}?autoplay=true',
                'fetch_referer': 'https://vidlink.pro/',
                'playback_headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Referer': 'https://vidlink.pro/',
                    'Origin': 'https://vidlink.pro',
                },
                'timeout_ms': 10000,
                'cache_ttl_sec': 3600,
            },
            {
                'name': 'vidfast_web',
                'label': 'Vidfast HD',
                'rank': 2,
                'enabled': True,
                'kind': 'tmdb_embed',
                'parser': 'webview_embed',
                'playback_mode': 'proxy',
                'enc_api': '',
                'movie_api': 'https://vidfast.pro/movie/{tmdb}?autoPlay=true',
                'tv_api': 'https://vidfast.pro/tv/{tmdb}/{season}/{episode}?autoPlay=true',
                'fetch_referer': 'https://vidfast.pro/',
                'playback_headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Referer': 'https://vidfast.pro/',
                    'Origin': 'https://vidfast.pro',
                },
                'timeout_ms': 10000,
                'cache_ttl_sec': 3600,
            },
            {
                'name': 'vidsrc_pm',
                'label': 'Vidsrc Global',
                'rank': 3,
                'enabled': True,
                'kind': 'tmdb_embed',
                'parser': 'webview_embed',
                'playback_mode': 'proxy',
                'enc_api': '',
                'movie_api': 'https://vidsrc.pm/embed/movie/{tmdb}',
                'tv_api': 'https://vidsrc.pm/embed/tv/{tmdb}/{season}/{episode}',
                'fetch_referer': 'https://vidsrc.pm/',
                'playback_headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Referer': 'https://vidsrc.pm/',
                    'Origin': 'https://vidsrc.pm',
                },
                'timeout_ms': 10000,
                'cache_ttl_sec': 3600,
            },
            {
                'name': 'vidlink',
                'label': 'Vidlink',
                'rank': 4,                     # معطّل مؤقتاً: يرجع روابط fzmovies.cms/net ميتة
                'enabled': False,
                'kind': 'tmdb_embed',          # يعمل بـ TMDB ID مباشرة
                'parser': 'vidlink',           # {stream:{qualities,captions}}
                'playback_mode': 'direct',     # MP4 خام — بلا بروكسي وبلا Referer
                # تشفير الـ TMDB ID (EncDecEndpoints — مجاني، 75 طلب/ث)
                'enc_api': 'https://enc-dec.app/api/enc-vidlink?text={tmdb}',
                # JSON الروابط: {stream:{qualities:{"1080":{url,codecName,size},...},captions:[{language,url,type}]}}
                'movie_api': 'https://vidlink.pro/api/b/movie/{enc}?multiLang=0',
                'tv_api': 'https://vidlink.pro/api/b/tv/{enc}/{season}/{episode}?multiLang=0',
                # ⚠️ حرفياً كما هي: UA مشغّل وبلا Referer — CDN يحظر الاثنين معاً
                'playback_headers': {
                    'User-Agent': 'ExoPlayerLib/2.21.0 (Linux;Android 14) INOCinema'
                },
                # UA لطلبات الاستخراج نفسها (متصفح — مواقع Cloudflare)
                'fetch_user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
                'timeout_ms': 8000,
                # كاش النتيجة: ساعة واحدة (يتطابق مع صلاحية روابط Vidlink)
                'cache_ttl_sec': 3600,
            },
            {
                # Videasy (10 سيرفرات خلف API واحد: cdn/lamovie/meine)
                # ⚠️ حالة النطاق 2026-11-17: نطاق المشغل videasy.to ميت عالمياً
                #    (Lame Delegation — خوادم أسمائه ترفض الاستجابة) وAPI
                #    api.wecollege.net خلف Cloudflare يرفض IP مراكز البيانات.
                #    الوصفة كاملة والمحرك يدعمها 100% — عند عودة النطاق:
                #    جرّب من هاتف حقيقي ثم فعّل enabled=True من هنا فقط.
                'name': 'videasy',
                'label': 'Videasy',
                'rank': 5,
                'enabled': True,
                'kind': 'tmdb_embed',
                'parser': 'sources',           # {sources:[{url,quality}]}
                'playback_mode': 'proxy',      # m3u8 يحتاج Referer/Origin على كل مقطع
                # الخطوة 1: seed (يرجع {"seed":"..."}) — من جهاز المستخدم
                'enc_api': 'https://api.wecollege.net/seed?mediaId={tmdb}',
                # الخطوة 2: الروابط المشفرة (نص base64url) — النطاق قابل للتدوير من هنا
                'movie_api': 'https://api.wecollege.net/cdn/sources-with-title?title={title}&mediaType=Movie&year={year}&tmdbId={tmdb}&imdbId={imdb}&enc=2&seed={seed}',
                'extra_movie_apis': [
                    'https://api.wecollege.net/lamovie/sources-with-title?title={title}&mediaType=Movie&year={year}&tmdbId={tmdb}&imdbId={imdb}&enc=2&seed={seed}',
                    'https://api.wecollege.net/meine/sources-with-title?title={title}&mediaType=Movie&year={year}&tmdbId={tmdb}&imdbId={imdb}&enc=2&seed={seed}',
                ],
                'tv_api': 'https://api.wecollege.net/cdn/sources-with-title?title={title}&mediaType=TV%20Series&year={year}&tmdbId={tmdb}&imdbId={imdb}&seasonId={season}&episodeId={episode}&enc=2&seed={seed}',
                'extra_tv_apis': [
                    'https://api.wecollege.net/lamovie/sources-with-title?title={title}&mediaType=TV%20Series&year={year}&tmdbId={tmdb}&imdbId={imdb}&seasonId={season}&episodeId={episode}&enc=2&seed={seed}',
                ],
                # الخطوة 3: فك التشفير عبر باب enc-dec (POST {text,id,seed})
                'decrypt_api': 'https://enc-dec.app/api/dec-videasy',
                # ترويسات التشغيل: هوية متصفح + Referer/Origin المشغل
                'playback_headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Referer': 'https://player.videasy.net/',
                    'Origin': 'https://player.videasy.net',
                },
                'fetch_user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                'timeout_ms': 8000,
                'cache_ttl_sec': 1800,
            },
            {
                # Vixsrc — m3u8 خلف Cloudflare (يعمل من IP المنازل لا مراكز البيانات)
                # الوصفة مختبرة المنطق في البحث السابق (src → صفحة → token+url)
                # v13.5: مفعّل بتوجيه المالك (2026-11-17) — الاستخراج محلي من
                # هاتف المستخدم؛ 403 من مراكز البيانات طبيعي ومتوقع.
                'name': 'vixsrc',
                'label': 'Vixsrc',
                'rank': 1,
                'enabled': True,
                'kind': 'tmdb_embed',
                'parser': 'vixsrc',
                'playback_mode': 'proxy',      # حقن Referer/Origin/UA عبر البروكسي المحلي
                'enc_api': '',
                'movie_api': 'https://vixsrc.to/api/movie/{tmdb}',
                'tv_api': 'https://vixsrc.to/api/tv/{tmdb}/{season}/{episode}',
                'playback_headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
                    'Referer': 'https://vixsrc.to/',
                    'Origin': 'https://vixsrc.to',
                },
                'fetch_user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
                'timeout_ms': 8000,
                'cache_ttl_sec': 3600,
            },
            {
                # ==============================================================
                # v13.5 — VIDFAST (rank 4, مفعّل بتوجيه المالك 2026-11-17)
                #
                # تدفّق المراحل (موثّق من EncDecEndpoints/samples + فحصنا الحي
                # 2026-11-17: صفحة المشغّل حيّة وتسلّم en/token من أي IP؛
                # POST المرحلة الأولى يرفض IP مراكز البيانات بـ 404 زائف
                # تماماً كسلوك Vixsrc — التنفيذ محلي على هاتف المستخدم):
                #   1) GET  movie_api/tv_api (صفحة المشغّل) → استخراج en/token
                #      عبر token_regex (GET بلا X-Requested-With وإلا 403!)
                #   2) GET  enc_api?text={token}&stage=1 → {stage1: url, token}
                #   3) POST stage1 (Referer + XRW + X-Csrf-Token) → نص مشفّر
                #   4) GET  stage2_api?text={stage1}&stage=2 → {servers, stream, token}
                #   5) POST servers → نص → decrypt_api → [{data}, ...]
                #   6) POST {stream}/{data} لكل سيرفر → نص → decrypt_api →
                #      JSON نهائي تقرؤه قاعدة "sources"
                # parser: 'vidfast' = القاعدة المرحلية العامة (المحرك v3.1.67)
                # ==============================================================
                'name': 'vidfast',
                'label': 'Vidfast',
                'rank': 2,
                'enabled': True,
                'kind': 'tmdb_embed',
                'parser': 'vidfast',           # القاعدة المرحلية (stage1 → stage2 → dec)
                'playback_mode': 'proxy',      # m3u8 يحتاج Referer/Origin على كل مقطع
                'movie_api': 'https://vidfast.vc/movie/{tmdb}',
                'tv_api': 'https://vidfast.vc/tv/{tmdb}/{season}/{episode}',
                'enc_api': 'https://enc-dec.app/api/enc-vidfast?text={token}&stage=1',
                'stage2_api': 'https://enc-dec.app/api/enc-vidfast?text={stage1}&stage=2',
                'decrypt_api': 'https://enc-dec.app/api/dec-vidfast',
                # استخراج en/token من HTML صفحة المشغّل (RSC المهرّب)
                'token_regex': r'\\"(?:en|token)\\":\\"(.*?)\\"',
                'fetch_referer': 'https://vidfast.vc/',
                'playback_headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Referer': 'https://vidfast.vc/',
                    'Origin': 'https://vidfast.vc',
                },
                'fetch_user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36',
                'timeout_ms': 12000,
                'cache_ttl_sec': 1800,
            },
            {
                # v13.5 — VIDCORE (rank 5, مفعّل): نفس تدفّق vidfast حرفياً
                # (نفس بنية المشغّل Next.js — عائلة واحدة) بنطاق وأبواب
                # enc-dec خاصة به. فُحص حياً 2026-11-17: الصفحة حيّة وتسلّم
                # token، والمرحلة الأولى ترفض IP المركز بأخطاء 404 زائفة —
                # يعمل محلياً من هاتف المستخدم.
                'name': 'vidcore',
                'label': 'Vidcore',
                'rank': 3,
                'enabled': True,
                'kind': 'tmdb_embed',
                'parser': 'vidfast',           # نفس القاعدة المرحلية العامة
                'playback_mode': 'proxy',
                'movie_api': 'https://vidcore.io/movie/{tmdb}',
                'tv_api': 'https://vidcore.io/tv/{tmdb}/{season}/{episode}',
                'enc_api': 'https://enc-dec.app/api/enc-vidcore?text={token}&stage=1',
                'stage2_api': 'https://enc-dec.app/api/enc-vidcore?text={stage1}&stage=2',
                'decrypt_api': 'https://enc-dec.app/api/dec-vidcore',
                'token_regex': r'\\"(?:en|token)\\":\\"(.*?)\\"',
                'fetch_referer': 'https://vidcore.io/',
                'playback_headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Referer': 'https://vidcore.io/',
                    'Origin': 'https://vidcore.io',
                },
                'fetch_user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36',
                'timeout_ms': 12000,
                'cache_ttl_sec': 1800,
            },
            {
                'name': 'vidup',
                'label': 'Vidup',
                'rank': 4,
                'enabled': True,
                'kind': 'tmdb_embed',
                'parser': 'vidfast',
                'playback_mode': 'proxy',
                'movie_api': 'https://vidup.to/movie/{tmdb}',
                'tv_api': 'https://vidup.to/tv/{tmdb}/{season}/{episode}',
                'enc_api': 'https://enc-dec.app/api/enc-vidup?text={token}&stage=1',
                'stage2_api': 'https://enc-dec.app/api/enc-vidup?text={stage1}&stage=2',
                'decrypt_api': 'https://enc-dec.app/api/dec-vidup',
                'token_regex': r'\\"(?:en|token)\\":\\"(.*?)\\"',
                'fetch_referer': 'https://vidup.to/',
                'playback_headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36',
                    'Referer': 'https://vidup.to/',
                    'Origin': 'https://vidup.to',
                },
                'fetch_user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36',
                'timeout_ms': 12000,
                'cache_ttl_sec': 1800,
            },
        ],

        # ======================================================================
        # v13.5 — HYBRID CATALOG (الموجة 2: المحتوى العربي/التركي)
        # ======================================================================
        # معمارية متفق عليها (2026-11-17): السيرفر لا يكشط أبداً — يسلّم
        # التطبيق «خريطة الصفوف» فقط (مزود + مسار + فلتر عنوان + حد)،
        # والتطبيق يكشط محلياً من جهاز المستخدم ثم يطابق عكسياً مع TMDB
        # عبر /api/search (بطاقة مطابقة = هوية TMDB كاملة: بوستر/تقييم/
        # تشغيل بالمزودين العالميين؛ غير مطابقة = بطاقة المزود كما هي).
        # النتيجة تُخزَّن جماعياً عبر /api/page-cache (مفتاح hybrid:...)
        # فيصل المستخدم التالي فورياً بلا كشط.
        #
        # الحقول:
        #   title_filter : regex على عنوان البطاقة الخام ليصطفّ نوع الصف
        #   title_exclude: regex استبعاد (مترجم/مدبلج عن الصف العربي...)
        #   type         : series | movies (نوع القسم في التطبيق)
        #   providers[]  : name = مفتاح مزود في providers[] أعلاه،
        #                  path = مسار الكتالوج (متغير {page} متاح)
        #   title_clean  : regexات إزالة الزوايد (مشاهدة/فيلم/الحلقة NN...)
        # كل شيء قابل للتعديل من هنا بلا APK: إضافة صف، تدوير مسار،
        # تعطيل مزود داخل صف، أو رفع/خفض الحدود.
        #
        # حالة المزودين (فحص حي 2026-11-17):
        #   qfilm   : حي — category.php?cat= يفلتر فعلاً (الحاوية
        #             ul.pm-ul-browse-videos)، بوسترات data-echo مطلقة.
        #   larroza : حي — newvideos1.php يجلب المسلسلات التركية/المدبلجة
        #             والعربية بحلقاتها (يُدمج العنوان المنظّف للتكرار).
        #   akwam   : ميت — الدومين انتهى (expireddomains)؛ مُستبعد.
        'hybrid_catalog': {
            'enabled': True,
            'tmdb_match': True,          # المطابقة العكسية مع TMDB مفعّلة
            'match_limit': 20,           # أقصى بطاقات تُطابق لكل صف (Budget)
            'row_item_limit': 20,        # أقصى بطاقة في الصف بعد الدمج
            'cache_ttl_sec': 12 * 3600,  # صلاحية كاش الصف الجماعي
            'search_provider_limit': 10, # حد بطاقات البحث الموحّد للمزودين
            # تنظيف عناوين البطاقات قبل مطابقة TMDB (يُطبَّق بالترتيب)
            'title_clean': [
                r'^مشاهدة\s+',
                r'^(مسلسل|فيلم|انمي|أنمي)\s+',
                r'\s+الحلقة\s+\S+.*$',
                r'\s+الموسم\s+\S+.*$',
                r'\s*\(\d{4}\)\s*',
                r'\s+(كامل|كاملة|جميع الحلقات|اون لاين|أون لاين|مترجم|مترجمة|مدبلج|مدبلجة|بالمصري|HD|4K|HD264|webrip|بجودة عالية)\s*$',
                r'\s+(كامل|كاملة|جميع الحلقات|اون لاين|أون لاين|مترجم|مترجمة|مدبلج|مدبلجة|بالمصري|HD|4K|webdl|blu-ray)\b',
            ],
            'rows': [
                {
                    # v13.6: مسار المسلسلات المخصص بدل خلاطة newvideos1 —
                    # كان الفلتر العربي ينجو منها بـ5-10 بطاقات فقط لكل
                    # صفحة (سبب بطاقات 5-6) + qfilm كمزود ثانٍ.
                    'key': 'arabic_series',
                    'title_ar': 'مسلسلات عربية',
                    'title_en': 'Arabic Series',
                    'type': 'series',
                    'title_filter': r'مسلسل',
                    'title_exclude': r'مترجم|مدبلج|تركي',
                    'providers': [
                        {'name': 'larroza', 'path': '/moslslat4.php?page={page}'},
                        {'name': 'qfilm', 'path': '/moslslat.php?page={page}'},
                    ],
                },
                {
                    'key': 'arabic_movies',
                    'title_ar': 'أفلام عربية',
                    'title_en': 'Arabic Movies',
                    'type': 'movies',
                    'title_filter': r'فيلم',
                    'title_exclude': r'مترجم|مدبلج',
                    'providers': [
                        {'name': 'qfilm', 'path': '/category.php?cat=aflam-araby&page={page}'},
                        {'name': 'larroza', 'path': '/newvideos1.php?page={page}'},
                    ],
                },
                {
                    'key': 'turkish_drama',
                    'title_ar': 'دراما تركية',
                    'title_en': 'Turkish Drama',
                    'type': 'series',
                    'title_filter': r'مسلسل.*مترجم',
                    'title_exclude': r'',
                    'providers': [
                        {'name': 'larroza', 'path': '/newvideos1.php?page={page}'},
                    ],
                },
                {
                    'key': 'dubbed',
                    'title_ar': 'مدبلج',
                    'title_en': 'Dubbed',
                    'type': 'movies',
                    'title_filter': r'مدبلج',
                    'title_exclude': r'',
                    'providers': [
                        {'name': 'qfilm', 'path': '/category.php?cat=dubbed-movies&page={page}'},
                        {'name': 'larroza', 'path': '/newvideos1.php?page={page}'},
                    ],
                },
            ],
        },
    })


# ==============================================================================
# 3. مسار الرئيسية (الأقسام الستة الغنية)
# ==============================================================================

@app.route('/api/home', methods=['GET'])
def get_home():
    # v3.1.47 — لغة المحتوى (lang من التطبيق؛ الافتراضي ar-SA كما كان).
    lang = normalize_lang(request.args.get('lang', ''))
    CACHE_KEY = f'home_data_v7:{lang}'
    cached = get_cached(CACHE_KEY)
    if cached is not None:
        return jsonify(cached)

    try:
        trending_movies = []
        trending_tv = []
        top_rated_movies = []
        action_movies = []
        family_animation = []
        kdrama_series = []

        try:
            # v13.6: عبر tmdb_get — مهلة/429 عابرة كانت تُسقط قسماً
            # كاملاً ثم يُخزّن الناقص 6 ساعات لكل المستخدمين.
            m_res = tmdb_get(
                f'{TMDB_BASE_URL}/trending/movie/week?api_key={TMDB_API_KEY}&language={lang}',
                timeout=2.5
            )
            if m_res is not None and m_res.status_code == 200:
                trending_movies = [
                    {
                        'id': str(m.get('id', '')),
                        'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(m.get('original_title') or m.get('title', '')))}",
                        'title': m.get('title') or m.get('original_title', ''),
                        'original_title': m.get('original_title', ''),
                        'poster': format_poster(m.get('poster_path')),
                        'backdrop': format_backdrop(m.get('backdrop_path') or m.get('poster_path')),
                        'rating': round(m.get('vote_average', 0), 1),
                        'tags': ['TMDB', str(m.get('release_date', ''))[:4] if m.get('release_date') else '2026'],
                        'type': 'movie',
                    }
                    for m in m_res.json().get('results', [])[:10]
                    if m.get('poster_path')
                ]
        except Exception as e:
            print(f"⚠️ Trending Movies Error: {e}")

        try:
            t_res = tmdb_get(
                f'{TMDB_BASE_URL}/trending/tv/week?api_key={TMDB_API_KEY}&language={lang}',
                timeout=2.5
            )
            if t_res is not None and t_res.status_code == 200:
                trending_tv = [
                    {
                        'id': str(t.get('id', '')),
                        'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(t.get('original_name') or t.get('name', '')))}",
                        'title': t.get('name') or t.get('original_name', ''),
                        'original_title': t.get('original_name', ''),
                        'poster': format_poster(t.get('poster_path')),
                        'backdrop': format_backdrop(t.get('backdrop_path') or t.get('poster_path')),
                        'rating': round(t.get('vote_average', 0), 1),
                        'tags': ['TMDB', str(t.get('first_air_date', ''))[:4] if t.get('first_air_date') else '2026'],
                        'type': 'tv',
                    }
                    for t in t_res.json().get('results', [])[:10]
                    if t.get('poster_path')
                ]
        except Exception as e:
            print(f"⚠️ Trending TV Error: {e}")

        try:
            top_res = tmdb_get(
                f'{TMDB_BASE_URL}/movie/top_rated?api_key={TMDB_API_KEY}&language={lang}',
                timeout=2.5
            )
            if top_res is not None and top_res.status_code == 200:
                top_rated_movies = [
                    {
                        'id': str(m.get('id', '')),
                        'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(m.get('original_title') or m.get('title', '')))}",
                        'title': m.get('title') or m.get('original_title', ''),
                        'original_title': m.get('original_title', ''),
                        'poster': format_poster(m.get('poster_path')),
                        'backdrop': format_backdrop(m.get('backdrop_path') or m.get('poster_path')),
                        'rating': round(m.get('vote_average', 0), 1),
                        'tags': [section_tag('⭐ الأعلى تقييماً', lang), str(m.get('release_date', ''))[:4] if m.get('release_date') else ''],
                        'type': 'movie',
                    }
                    for m in top_res.json().get('results', [])[:10]
                    if m.get('poster_path')
                ]
        except Exception as e:
            print(f"⚠️ Top Rated Error: {e}")

        try:
            action_url = f'{TMDB_BASE_URL}/discover/movie?api_key={TMDB_API_KEY}&with_genres=28&sort_by=popularity.desc&language={lang}'
            action_res = tmdb_get(action_url, timeout=2.5)
            if action_res is not None and action_res.status_code == 200:
                action_movies = [
                    {
                        'id': str(m.get('id', '')),
                        'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(m.get('original_title') or m.get('title', '')))}",
                        'title': m.get('title') or m.get('original_title', ''),
                        'original_title': m.get('original_title', ''),
                        'poster': format_poster(m.get('poster_path')),
                        'backdrop': format_backdrop(m.get('backdrop_path') or m.get('poster_path')),
                        'rating': round(m.get('vote_average', 0), 1),
                        'tags': [section_tag('💥 أكشن', lang), str(m.get('release_date', ''))[:4] if m.get('release_date') else ''],
                        'type': 'movie',
                    }
                    for m in action_res.json().get('results', [])[:10]
                    if m.get('poster_path')
                ]
        except Exception as e:
            print(f"⚠️ Action Movies Error: {e}")

        try:
            family_url = f'{TMDB_BASE_URL}/discover/movie?api_key={TMDB_API_KEY}&with_genres=16,10751&sort_by=popularity.desc&language={lang}'
            family_res = tmdb_get(family_url, timeout=2.5)
            if family_res is not None and family_res.status_code == 200:
                family_animation = [
                    {
                        'id': str(m.get('id', '')),
                        'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(m.get('original_title') or m.get('title', '')))}",
                        'title': m.get('title') or m.get('original_title', ''),
                        'original_title': m.get('original_title', ''),
                        'poster': format_poster(m.get('poster_path')),
                        'backdrop': format_backdrop(m.get('backdrop_path') or m.get('poster_path')),
                        'rating': round(m.get('vote_average', 0), 1),
                        'tags': [section_tag('🍿 عائلي', lang), str(m.get('release_date', ''))[:4] if m.get('release_date') else ''],
                        'type': 'movie',
                    }
                    for m in family_res.json().get('results', [])[:10]
                    if m.get('poster_path')
                ]
        except Exception as e:
            print(f"⚠️ Family Animation Error: {e}")

        try:
            kdrama_url = f'{TMDB_BASE_URL}/discover/tv?api_key={TMDB_API_KEY}&with_original_language=ko&sort_by=popularity.desc&language={lang}'
            kdrama_res = tmdb_get(kdrama_url, timeout=2.5)
            if kdrama_res is not None and kdrama_res.status_code == 200:
                kdrama_series = [
                    {
                        'id': str(t.get('id', '')),
                        'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(t.get('original_name') or t.get('name', '')))}",
                        'title': t.get('name') or t.get('original_name', ''),
                        'original_title': t.get('original_name', ''),
                        'poster': format_poster(t.get('poster_path')),
                        'backdrop': format_backdrop(t.get('backdrop_path') or t.get('poster_path')),
                        'rating': round(t.get('vote_average', 0), 1),
                        'tags': [section_tag('🌟 كوري', lang), str(t.get('first_air_date', ''))[:4] if t.get('first_air_date') else ''],
                        'type': 'tv',
                    }
                    for t in kdrama_res.json().get('results', [])[:10]
                    if t.get('poster_path')
                ]
        except Exception as e:
            print(f"⚠️ KDrama Error: {e}")

        # v12.1 (Phase 1 — Tiered Architecture): Akwam fallback removed.
        # If TMDB returns empty trending lists (timeout/rate-limit),
        # the server simply returns empty sections — the Android app
        # handles empty data gracefully (no Akwam scraping on server).

        sections_list = [
            {
                'key': 'trending_movies',
                'title': '🔥 الأفلام الأكثر شهرة',
                'has_see_all': True,
                'see_all_params': {'type': 'movies', 'page': 1},
                'items': trending_movies,
            },
            {
                'key': 'trending_tv',
                'title': '📺 المسلسلات الأكثر مشاهدة',
                'has_see_all': True,
                'see_all_params': {'type': 'series', 'page': 1},
                'items': trending_tv,
            }
        ]

        if top_rated_movies:
            sections_list.append({
                'key': 'top_rated_movies',
                'title': '⭐ الأفلام الأعلى تقييماً',
                'has_see_all': False,
                'see_all_params': {},
                'items': top_rated_movies,
            })

        if action_movies:
            sections_list.append({
                'key': 'action_movies',
                'title': '💥 قمة الأكشن والإثارة',
                'has_see_all': False,
                'see_all_params': {},
                'items': action_movies,
            })

        if family_animation:
            sections_list.append({
                'key': 'family_animation',
                'title': '🍿 سينما العائلة والأنيميشن',
                'has_see_all': False,
                'see_all_params': {},
                'items': family_animation,
            })

        if kdrama_series:
            sections_list.append({
                'key': 'kdrama_series',
                'title': '🌟 أعمال حصرية / مسلسلات كورية',
                'has_see_all': False,
                'see_all_params': {},
                'items': kdrama_series,
            })

        # v3.1.47 — أسماء الأقسام بلغة الطلب (المفاتيح المعروفة فقط؛
        # أي قسم جديد من السيرفر يبقى بعنوانه الأصلي دون تحديث التطبيق).
        if is_en(lang):
            for s in sections_list:
                if s.get('key') in EN_SECTION_TITLES:
                    s['title'] = EN_SECTION_TITLES[s['key']]

        result = {
            'status': 'success',
            'data': sections_list
        }

        # v13.6 — بوابة نظافة الكاش: لا نُخزّن إلا إذا نجح القسمان الأساسيان
        # (trending دائماً ممتلئ عند TMDB؛ فراغه = فشل). النتيجة الناقصة
        # تُرجَع للطالب دون تخزين فيعيد المستخدم التالي المحاولة فوراً، بدل
        # تقديم رئيسية منقوصة لكل المستخدمين 6 ساعات.
        if trending_movies and trending_tv:
            set_cached(CACHE_KEY, result)
        else:
            print('⚠️ Home cache skipped — core sections incomplete (TMDB throttling?)')
        return jsonify(result)

    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


# ==============================================================================
# 4. مسار الكتالوج والفلترة
# ==============================================================================

@app.route('/api/catalog', methods=['GET'])
def get_catalog():
    """v12.1 (Phase 1 — Tiered Architecture): Catalog now comes from TMDB
    Discover instead of scraping Akwam. The Android app code is unchanged
    because the response shape is identical.

    Filter mapping (legacy Akwam sections → TMDB language filter):
      section=29 (Arabic)    → with_original_language=ar
      section=30 (Foreign)   → no filter (any non-Arabic falls through)
      section=31 (Indian)   → with_original_language=hi
      section=32 (Turkish)   → with_original_language=tr
      section=0  (All)       → no filter

    Cache TTL extended to 24h (was 6h) because catalog data is stable.
    """
    cat_type = request.args.get('type', 'movies').lower()  # movies | series
    page = request.args.get('page', '1')
    section = request.args.get('section', '')
    category = request.args.get('category', '')  # legacy: Akwam genre ID
    year = request.args.get('year', '')
    quality = request.args.get('quality', '')  # ignored — TMDB has no quality filter
    # v3.1.47 — لغة المحتوى (توجيه المالك) + مفتاح كاش لكل لغة.
    lang = normalize_lang(request.args.get('lang', ''))

    cache_key = f'catalog:{cat_type}:{page}:{section}:{category}:{year}:{lang}'
    cached = get_cached(cache_key)
    if cached is not None:
        return jsonify(cached)

    tmdb_type = 'movie' if cat_type == 'movies' else 'tv'

    # Build TMDB Discover params
    discover_params = {
        'api_key': TMDB_API_KEY,
        'language': lang,
        'page': page,
        'sort_by': 'popularity.desc',
        'include_adult': 'false',
    }

    # Section → with_original_language
    section_lang_map = {
        '29': 'ar',   # عربي
        '31': 'hi',   # هندي
        '32': 'tr',   # تركي
        # '30' (أجنبي) و '0' (الكل) → بدون فلتر لغة
    }
    if section in section_lang_map:
        discover_params['with_original_language'] = section_lang_map[section]

    # Category → with_genres (TMDB genre IDs)
    if category and category.isdigit():
        discover_params['with_genres'] = category

    # Year filter
    if year and year.isdigit():
        if tmdb_type == 'movie':
            discover_params['primary_release_date.gte'] = f'{year}-01-01'
            discover_params['primary_release_date.lte'] = f'{year}-12-31'
        else:
            discover_params['first_air_date.gte'] = f'{year}-01-01'
            discover_params['first_air_date.lte'] = f'{year}-12-31'

    try:
        discover_url = f'{TMDB_BASE_URL}/discover/{tmdb_type}'
        # v13.6: إعادة محاولة واحدة محترمة قبل إعلان 502 — أول 429 عابرة
        # كانت تقتل الصفحة 2+ ويظن التطبيق أنها نهاية القائمة فيوقف التمرير.
        res = tmdb_get(discover_url, params=discover_params, timeout=4)
        if res is None or res.status_code != 200:
            code = res.status_code if res is not None else 'network-error'
            return jsonify({'status': 'error', 'message': f'TMDB returned {code}'}), 502

        data = res.json()
        results = data.get('results', [])
        total_pages = data.get('total_pages', 1)
        current_page = data.get('page', int(page))

        # Build items with the same shape as /api/home and the old Akwam parser
        items = []
        for r in results:
            if not r.get('poster_path'):
                continue  # skip items without posters
            title = r.get('title') or r.get('name') or r.get('original_title') or (
                'Unavailable' if is_en(lang) else 'غير متوفر')
            orig_title = r.get('original_title') or r.get('original_name') or ''
            date_field = r.get('release_date') or r.get('first_air_date') or ''
            year_tag = date_field[:4] if date_field else ''

            items.append({
                'id': str(r.get('id', '')),
                'title': title,
                'original_title': orig_title,
                'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(orig_title or title))}",
                'poster': format_poster(r.get('poster_path')),
                'backdrop': format_backdrop(r.get('backdrop_path') or r.get('poster_path')),
                'rating': round(r.get('vote_average', 0), 1),
                'tags': ['TMDB', year_tag] if year_tag else ['TMDB'],
                'type': 'movie' if tmdb_type == 'movie' else 'tv',
            })

        result = {
            'status': 'success',
            'data': {
                'type': cat_type,
                'filters': {
                    'section': section or 'all',
                    'category': category or 'all',
                    'year': year or 'all',
                    'quality': quality or 'all',
                },
                'current_page': current_page,
                'total_pages': total_pages,
                'has_next_page': current_page < total_pages,
                'items_count': len(items),
                'items': items,
            },
        }

        # v12.1: 24h cache for catalog (longer than 6h default — catalog is stable)
        set_cached(cache_key, result, ttl=24 * 3600)
        return jsonify(result)

    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


# ==============================================================================
# 5. مسار البحث الشامل عبر TMDB
# ==============================================================================

@app.route('/api/search', methods=['GET'])
def search():
    query = request.args.get('q', '')
    if not query:
        return jsonify({'status': 'error', 'message': 'Query missing'}), 400

    # v3.1.47 — لغة المحتوى + مفتاح كاش لكل لغة.
    lang = normalize_lang(request.args.get('lang', ''))
    cache_key = f'search:{query.lower().strip()}:{lang}'
    cached = get_cached(cache_key)
    if cached is not None:
        return jsonify(cached)

    try:
        search_url = f'{TMDB_BASE_URL}/search/multi?api_key={TMDB_API_KEY}&query={quote(query)}&language={lang}'
        # v13.6: إعادة محاولة واحدة — كان فشل TMDB يعني سقوط كل مطابقات
        # الصف العربي جماعياً في أوقات الذروة (حتى 80 استعلاماً/جلسة).
        res = tmdb_get(search_url, timeout=5)

        if res is None or res.status_code != 200:
            # v13.6: فشل الشبكة ≠ «لا نتائج» — partial:true يتيح للتطبيق
            # (v3.1.74) إعادة المحاولة بدل اعتباره نهائياً. متوافق رجعياً.
            return jsonify({'status': 'success', 'data': [], 'partial': True})

        items = []
        for item in res.json().get('results', []):
            m_type = item.get('media_type')
            if m_type in ['movie', 'tv']:
                vote_avg = item.get('vote_average')
                rating = round(vote_avg, 1) if isinstance(vote_avg, (int, float)) else 0.0

                title = item.get('title') or item.get('name') or item.get('original_title') or (
                    'Untitled' if is_en(lang) else 'بدون عنوان')
                orig_title = item.get('original_name') or item.get('original_title') or ''
                poster_path = item.get('poster_path')

                raw_target = orig_title if orig_title else title
                search_target = clean_query_term(raw_target)

                sources = {
                    'akwam': f"{AKWAM_BASE_DOMAIN}/search?q={quote(search_target)}",
                    'larroza': f"{LARROZA_BASE_DOMAIN}/search.php?keywords={quote(search_target)}",
                    'moviz-time': f"https://moviz-time.cfd/?s={quote(search_target)}",
                    'qfilm': f"https://a.qfilm.tv/search.php?keywords={quote(search_target)}",
                    'egybest': f"{EGYBEST_BASE_DOMAIN}/search/{quote(search_target)}",
                }

                items.append({
                    'id': str(item.get('id', '')),
                    'url': sources['akwam'],
                    'sources': sources,
                    'title': title,
                    'original_title': orig_title,
                    'poster': format_poster(poster_path),
                    'backdrop': format_backdrop(item.get('backdrop_path') or poster_path),
                    'rating': rating,
                    'tags': ['TMDB'],
                    'type': m_type,
                })

        result = {'status': 'success', 'data': items}
        # v13.6: النتائج الممتلئة تُخزّن 24 ساعة (كانت 6) لتخفيف ضغط TMDB
        # من المطابقة العكسية؛ الفارغة ساعة واحدة فقط كي لا تُدفن مطابقة
        # فاشلة طويلاً.
        set_cached(cache_key, result, ttl=(24 * 3600) if items else 3600)
        return jsonify(result)

    except Exception as e:
        print(f"⚠️ Search Error: {e}")
        return jsonify({'status': 'success', 'data': [], 'partial': True})


# ==============================================================================
# 6. مسار تفاصيل المسلسلات (TMDB-First Architecture)
# ==============================================================================

@app.route('/api/series-details', methods=['GET'])
def get_series_details():
    series_url = request.args.get('url', '').strip()
    tmdb_id = request.args.get('id', '').strip()
    title = request.args.get('title', '').strip()
    orig_title = request.args.get('original_title', '').strip()
    selected_season = request.args.get('season', '1').strip()
    target_year = request.args.get('year', '').strip()
    # v3.1.47 — لغة المحتوى + مفتاح كاش لكل لغة.
    lang = normalize_lang(request.args.get('lang', ''))

    # استخراج TMDB ID أولاً لضمان الاعتماد على قاعدة البيانات العالمية
    clean_tmdb_id = resolve_tmdb_tv_id(tmdb_id or series_url, title=title, orig_title=orig_title, lang=lang)

    cache_key = f'series:v3:{clean_tmdb_id or series_url}:{selected_season}:{lang}'
    cached = get_cached(cache_key)
    if cached is not None:
        return jsonify(cached)

    # ══════════════════════════════════════════════════════════════════════════
    # المسار الأساسي 1: بناء بنية المسلسل كاملة عبر TMDB (يمنع أي Mismatch)
    # ══════════════════════════════════════════════════════════════════════════
    if clean_tmdb_id:
        try:
            tmdb_url = f'{TMDB_BASE_URL}/tv/{clean_tmdb_id}?api_key={TMDB_API_KEY}&language={lang}&append_to_response=credits,similar'
            res_tv_obj = requests.get(tmdb_url, headers=TMDB_HEADERS, timeout=4)
            if res_tv_obj.status_code == 200:
                res_tv = res_tv_obj.json()

                tv_title = res_tv.get('name') or title or ('Series' if is_en(lang) else 'مسلسل')
                tv_orig_title = res_tv.get('original_name') or orig_title or tv_title
                # v3.1.47 — قانون الرجوع للإنجليزية (توجيه المالك حرفياً):
                # وصف عربي فارغ على TMDB → نستعير الوصف الإنجليزي بدل الفراغ.
                overview = res_tv.get('overview', '')
                if not is_en(lang) and not overview.strip():
                    try:
                        fb_url = f'{TMDB_BASE_URL}/tv/{clean_tmdb_id}?api_key={TMDB_API_KEY}&language=en-US'
                        fb_res = requests.get(fb_url, headers=TMDB_HEADERS, timeout=4)
                        if fb_res.status_code == 200:
                            overview = fb_res.json().get('overview', '') or overview
                    except Exception:
                        pass

                # طاقم التمثيل بالصور الحقيقية
                cast = [
                    {
                        'name': c.get('name', ''),
                        'character': c.get('character', ''),
                        'profile': format_profile(c.get('profile_path')),
                    }
                    for c in res_tv.get('credits', {}).get('cast', [])[:10]
                ]

                # المسلسلات المشابهة
                similar = [
                    {
                        'id': str(s.get('id', '')),
                        'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(s.get('original_name') or s.get('name', '')))}",
                        'title': s.get('name') or s.get('original_name', ''),
                        'original_title': s.get('original_name', ''),
                        'poster': format_poster(s.get('poster_path')),
                        'backdrop': format_backdrop(s.get('backdrop_path') or s.get('poster_path')),
                        'rating': round(s.get('vote_average', 0), 1),
                        'tags': ['TMDB', str(s.get('first_air_date', ''))[:4] if s.get('first_air_date') else ''],
                        'type': 'tv',
                    }
                    for s in res_tv.get('similar', {}).get('results', [])[:10]
                    if s.get('poster_path')
                ]

                # قائمة المواسم
                seasons = []
                for s in res_tv.get('seasons', []):
                    s_num = s.get('season_number', 0)
                    if s_num > 0:
                        seasons.append({
                            'season_number': s_num,
                            'title': s.get('name') or (
                                f'Season {s_num}' if is_en(lang) else f'الموسم {s_num}'),
                            'episode_count': s.get('episode_count', 0),
                        })

                season_num = int(selected_season) if selected_season.isdigit() else 1
                ep_url = f'{TMDB_BASE_URL}/tv/{clean_tmdb_id}/season/{season_num}?api_key={TMDB_API_KEY}&language={lang}'
                res_ep = requests.get(ep_url, headers=TMDB_HEADERS, timeout=4).json()

                # صياغة استعلامات بحث ذكية وموحدة للحلقات
                episodes = []
                clean_base_title = clean_query_term(tv_title)
                clean_base_orig = clean_query_term(tv_orig_title)

                for ep in res_ep.get('episodes', []):
                    ep_num = ep.get('episode_number')
                    # v3.1.47 — عنوان الحلقة المعروض بلغة المحتوى؛
                    # search_title/search_orig_title يبقيان بصيغتهما
                    # العربية/اللاتينية (استعلامات مواقع المزودين).
                    ep_display = f"Episode {ep_num} - {ep.get('name', '')}" if is_en(lang) \
                        else f"الحلقة {ep_num} - {ep.get('name', '')}"
                    episodes.append({
                        'season_number': season_num,
                        'episode_number': ep_num,
                        'title': ep_display,
                        'search_title': f"{clean_base_title} الموسم {season_num} الحلقة {ep_num}",
                        'search_orig_title': f"{clean_base_orig} S{season_num:02d}E{ep_num:02d}",
                    })

                res_data = {
                    'status': 'success',
                    'data': {
                        'current_season': season_num,
                        'seasons': seasons,
                        'episodes': episodes,
                        'overview': overview,
                        'cast': cast,
                        'similar': similar,
                    },
                }
                set_cached(cache_key, res_data)
                return jsonify(res_data)
        except Exception as tmdb_err:
            print(f'⚠️ TMDB Primary Architecture Error: {tmdb_err}')

    # v12.1 (Phase 1 — Tiered Architecture): Akwam fallback removed.
    # When TMDB can't resolve the show, the server returns empty episodes.
    # The Android app detects this and scrapes Akwam locally on the user's
    # device via GenericScraper.scrapeSeriesFallback().
    return jsonify({
        'status': 'success',
        'data': {
            'current_season': 1,
            'seasons': [],
            'episodes': [],
            'overview': '',
            'cast': [],
            'similar': [],
        },
        'message': 'لم يتم العثور على حلقات لهذا المسلسل',
    })


# ==============================================================================
# 7. مسار تفاصيل الأفلام (مع صور الممثلين الحقيقية profile والأفلام المشابهة)
# ==============================================================================

@app.route('/api/movie-details', methods=['GET'])
def get_movie_details():
    tmdb_id = request.args.get('id', '').strip()
    title = request.args.get('title', '').strip()
    # v3.1.47 — لغة المحتوى + مفتاح كاش لكل لغة.
    lang = normalize_lang(request.args.get('lang', ''))

    cache_key = f'movie:v2:{tmdb_id or title}:{lang}'
    cached = get_cached(cache_key)
    if cached is not None:
        return jsonify(cached)

    clean_id = None
    if tmdb_id and tmdb_id.isdigit():
        clean_id = tmdb_id
    elif title:
        try:
            search_url = f'{TMDB_BASE_URL}/search/movie?api_key={TMDB_API_KEY}&query={quote(clean_query_term(title))}&language={lang}'
            res = requests.get(search_url, headers=TMDB_HEADERS, timeout=4)
            if res.status_code == 200:
                results = res.json().get('results', [])
                if results:
                    clean_id = str(results[0].get('id', ''))
        except Exception:
            pass

    if not clean_id:
        return jsonify({
            'status': 'success',
            'data': None,
            'message': 'لم يتم العثور على تفاصيل',
        })

    try:
        detail_url = f'{TMDB_BASE_URL}/movie/{clean_id}?api_key={TMDB_API_KEY}&language={lang}&append_to_response=credits,videos,similar'
        res = requests.get(detail_url, headers=TMDB_HEADERS, timeout=4)
        if res.status_code != 200:
            return jsonify({'status': 'success', 'data': None})

        data = res.json()
        # v3.1.47 — قانون الرجوع للإنجليزية (توجيه المالك حرفياً): وصف
        # عربي فارغ على TMDB → نستعير الوصف الإنجليزي بدل الفراغ.
        overview = data.get('overview', '')
        if not is_en(lang) and not overview.strip():
            try:
                fb_url = f'{TMDB_BASE_URL}/movie/{clean_id}?api_key={TMDB_API_KEY}&language=en-US&append_to_response=credits,videos,similar'
                fb_res = requests.get(fb_url, headers=TMDB_HEADERS, timeout=4)
                if fb_res.status_code == 200:
                    overview = fb_res.json().get('overview', '') or overview
            except Exception:
                pass
        result = {
            'status': 'success',
            'data': {
                'id': str(data.get('id', '')),
                'title': data.get('title', ''),
                'original_title': data.get('original_title', ''),
                'overview': overview,
                'release_date': data.get('release_date', ''),
                'runtime': data.get('runtime', 0),
                'rating': round(data.get('vote_average', 0), 1),
                'poster': format_poster(data.get('poster_path')),
                'backdrop': format_backdrop(data.get('backdrop_path')),
                'genres': [g.get('name', '') for g in data.get('genres', [])],
                'cast': [
                    {
                        'name': c.get('name', ''),
                        'character': c.get('character', ''),
                        'profile': format_profile(c.get('profile_path')),
                    }
                    for c in data.get('credits', {}).get('cast', [])[:10]
                ],
                'videos': [
                    {
                        'key': v.get('key', ''),
                        'name': v.get('name', ''),
                        'site': v.get('site', ''),
                        'type': v.get('type', ''),
                    }
                    for v in data.get('videos', {}).get('results', [])[:5]
                ],
                'similar': [
                    {
                        'id': str(s.get('id', '')),
                        'url': f"{AKWAM_BASE_DOMAIN}/search?q={quote(clean_query_term(s.get('original_title') or s.get('title', '')))}",
                        'title': s.get('title') or s.get('original_title', ''),
                        'original_title': s.get('original_title', ''),
                        'poster': format_poster(s.get('poster_path')),
                        'backdrop': format_backdrop(s.get('backdrop_path') or s.get('poster_path')),
                        'rating': round(s.get('vote_average', 0), 1),
                        'tags': ['TMDB', str(s.get('release_date', ''))[:4] if s.get('release_date') else ''],
                        'type': 'movie',
                    }
                    for s in data.get('similar', {}).get('results', [])[:10]
                    if s.get('poster_path')
                ],
            },
        }

        set_cached(cache_key, result)
        return jsonify(result)
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


# ==============================================================================
# 8. كاش صفحات المشاهدة والروابط المشترك (v2 — يدعم Referer وتفادي 403)
# ==============================================================================

@app.route('/api/page-cache', methods=['GET', 'POST'])
def handle_page_cache():
    if request.method == 'GET':
        cache_key = request.args.get('key')
        if not cache_key:
            return jsonify({'status': 'error', 'message': 'Missing key'}), 400

        cached_data = get_cached(f"page:v2:{cache_key}")
        if not cached_data:
            return jsonify({'status': 'success', 'data': None, 'url': None})

        # دعم الكاش القديم (نص عادي) والحديث (كائن يحوي url و referer)
        if isinstance(cached_data, dict):
            return jsonify({
                'status': 'success',
                'url': cached_data.get('url'),
                'referer': cached_data.get('referer'),
                'source': cached_data.get('source'),
                'data': cached_data
            })

        return jsonify({'status': 'success', 'url': cached_data, 'referer': None})

    elif request.method == 'POST':
        data = request.get_json(silent=True) or {}
        cache_key = data.get('key')
        target_url = data.get('url')
        referer = data.get('referer')
        source = data.get('source', 'generic')
        # v13.3 — THE GLOBAL-PROVIDER BUNDLE SEAT: حملة كائن `data` يُخزَّن
        # كما هو (حزمة سيرفرات+ترجمات مزود عالمي كاملة — Vidlink)؛ GET
        # يعيدة داخل data. القديم الذي لا يرسل data يعمل بلا أي تغيير.
        # v13.5 — THE HYBRID-ROW BUNDLE SEAT: صفوف الكتالوج الهجين تُخزَّن
        # بنفس المقعد دون url إلزامي (url يصبح '')؛ وttl اختياري من المتصل
        # (افتراضي 48 ساعة — الصفوف الهجينة تطلب 12 ساعة كي تتجدد سريعاً).
        bundle = data.get('data') if isinstance(data.get('data'), dict) else None

        # v13.6 — سدّ ثقب تسميم الكاش الجماعي: كان أي جهاز يفشل كشطه
        # يخزّن حزمة فارغة تُقدّم لكل المستخدمين حتى 48 ساعة. الآن:
        # بلا رابط وبلا حزمة ذات معنى → رفض التخزين فوراً.
        def _bundle_is_hollow(b):
            if not b:
                return True
            inner_items = b.get('items')
            if isinstance(inner_items, list) and not inner_items:
                return True
            return False

        if not target_url and (bundle is None or _bundle_is_hollow(bundle)):
            return jsonify({'status': 'error', 'message': 'Rejected: refusing to cache empty payload'}), 400

        if cache_key and (target_url or bundle is not None):
            payload = {
                'url': target_url or '',
                'referer': referer,
                'source': source,
                'cached_at': int(time.time())
            }
            if bundle is not None:
                payload['data'] = bundle
            ttl = data.get('ttl')
            if not isinstance(ttl, int) or ttl <= 0:
                ttl = 48 * 3600
            # حفظ الرابط مع الترويسات (الباقة تتحقق من صلاحية التوكن
            # بنفسها عند القراءة — sign=&t= داخل كل رابط)
            set_cached(f"page:v2:{cache_key}", payload, ttl=ttl)
            return jsonify({'status': 'success', 'message': 'Stream payload cached successfully'})

        return jsonify({'status': 'error', 'message': 'Invalid payload'}), 400


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)

