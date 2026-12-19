"""Find the right tool in a large pool from a short request, in Vietnamese or English.

The hub's lazy tier (mcp_hub) keeps hundreds of tool schemas out of the prompt and offers one
search tool instead, so a turn only pays for the tools it uses. That only saves anything when
the search finds the right tool. A miss makes the model search again with the whole context
each time, and after a couple of misses it tells the owner the source cannot do the job. On a
real brain (778 tools, 55 everyday requests) the earlier plain word count found the right tool
for only 20 requests.

The causes, and how this module answers each one:

  - Requests come in Vietnamese while tool descriptions are in English: "doanh thu", "lịch sử
    tin nhắn" and "chi phí" never occur in a description. At best nothing matched; at worst a
    source matched because its LABEL shared a syllable (the "thu" of "doanh thu" picked the
    account "Ngọc Thu"). The concept table maps everyday business words of both languages to
    the English words tool authors write, and a known phrase is consumed as a whole so its
    syllables cannot match on their own.
  - All words weighed the same, yet "list" and "get" sit in half the pool while "history" sits
    in a few tools. Words are now weighted by rarity in this pool (BM25), and a word in the
    tool's own name earns a flat bonus.
  - Long descriptions won just by being long. BM25 corrects for length, so the skill loader,
    whose description names dozens of skills, no longer tops every search.
  - Naming a source changed little. A request naming one ("zalo", "Quán Cá Biển", "google
    ads") now ranks that source's tools first and shows other sources only when they match
    clearly better.
  - Several accounts of the same kind (three POS shops, three Zalo accounts) expose identical
    tools, so one tool came back three times and pushed the useful ones off the list. Identical
    tools are grouped and shown once, with the other accounts named beside it.
  - A request that only named a source, or matched nothing, came back empty. The first now
    lists that source's tools; the second retries with spelling-corrected words.

Everything here is a pure function over plain dicts (no I/O, no hub state), so tests can feed
a pool straight in.
"""

from __future__ import annotations

import difflib
import math
import re
import unicodedata
from collections import Counter, defaultdict

# ---------------------------------------------------------------- normalising text

_SPLIT_RE = re.compile(r'[^0-9a-z]+')
_CAMEL_RE = re.compile(r'([a-z0-9])([A-Z])')


def fold(text: str) -> str:
    """Lowercase, no diacritics, đ -> d. "Quán Cá Biển" and "quan ca bien" fold to the same string."""
    plain = str(text or '').replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFD', plain)
    return ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn').lower()


def stem(word: str) -> str:
    """Plural to singular, the only inflection that matters for tool names (orders/order, posts/post)."""
    plural = len(word) > 3 and word.endswith('s') and not word.endswith('ss')
    return word[:-1] if plural else word


def words(text: str) -> list:
    """Folded, stemmed words of 2+ characters. Splits snake_case, kebab-case and camelCase."""
    spaced = _CAMEL_RE.sub(r'\1 \2', str(text or ''))
    return [stem(piece) for piece in _SPLIT_RE.split(fold(spaced)) if len(piece) >= 2]


def _table_rows(table: str):
    """(left, right) of every `left => right` line of a text table; '#' lines are headings."""
    for line in table.splitlines():
        line = line.strip()
        if line and not line.startswith('#'):
            left, right = line.split('=>')
            yield left.strip(), right.strip()


# ---------------------------------------------------------------- concepts

# What people ask for, in the words tool authors use. Left: the ways people type it, folded (no
# diacritics), separated by "|". Right: English words found in tool names and descriptions; a
# "/" splits it into several things asked for at once ("dang bai" = a post AND publishing it).
# The longest phrase wins, so "don hang" is read before "hang" and "lich su" before "lich".
# Entries stay generic (business, messaging, content, files, web): a brain may connect anything.
_CONCEPT_TABLE = """
# sales and reporting
doanh thu | doanh so | ban duoc | revenue | sale | sales | turnover => revenue sale statistic analytic report total
bao cao | thong ke | so lieu | chi so | report | statistic | statistics | analytics | metric | metrics => report statistic analytic metric
loi nhuan | lai lo | profit => profit revenue report
chi phi | chi tieu | tieu bao nhieu | ngan sach | cost | spend | budget => cost spend budget metric report
don hang | don | order | orders => order
chot don | len don | tao don => order create
chua giao | dang giao | giao hang | van chuyen | ship | shipping | delivery => shipping delivery shipment status order
tra hang | hoan hang | hoan tien | refund | return => refund return
khach hang | khach | nguoi mua | customer | buyer | client => customer contact
lien he | danh ba | contact | contacts => contact
san pham | mat hang | hang hoa | product | item | sku => product item variation
ton kho | kho hang | kho | inventory | stock | warehouse => inventory stock warehouse
chuyen kho | transfer => transfer warehouse
kiem kho | kiem ke | stocktake | stocktaking => stocktaking inventory
nhap hang | mua hang | nha cung cap | purchase | supplier | vendor => purchase supplier
gia ban | gia | price | pricing => price
khuyen mai | giam gia | uu dai | promotion | discount => promotion discount coupon
ma giam gia | voucher | coupon => voucher coupon promotion
doi soat | cong no | thu chi | so quy | giao dich | reconciliation | transaction | debt | payment | thanh toan => reconciliation transaction payment debt
hoa don dien tu | e invoice | einvoice => invoice e_invoice
hoa don | invoice | bill => invoice
combo | bundle => combo bundle
livestream | live => livestream live
san thuong mai dien tu | shopee | lazada | tiktok shop | marketplace => commerce marketplace
# people and conversations
tin nhan | nhan tin | message | messages | chat | inbox => message conversation chat inbox
lich su | history | qua khu => history
cuoc tro chuyen | hoi thoai | thread | conversation => thread conversation chat
nhom | group => group thread
ban be | ket ban | friend => friend
thanh vien | member => member
binh luan | comment | comments => comment
tra loi | phan hoi | reply | respond => reply
nhac den | mention => mention
cam xuc | tha tim | reaction | react => reaction
nguoi theo doi | follower | followers => follower
email | e mail | thu dien tu | mail | gmail => email mail message
ban tin | newsletter => newsletter
goi dien | cuoc goi | call => call
# content and publishing
bai dang | bai viet | post | posts | article => post article
dang bai | dang len | publish => post / publish create
len lich | hen gio | dat lich | schedule => schedule scheduled
bi loi | that bai | loi | failed | error => failed error
gio dang tot nhat | gio tot nhat | thoi diem tot nhat | best time => best time
hinh anh | buc anh | image | photo | picture => image photo media
video | clip => video media
tep | file | tai lieu | document => file document
blog => post blog
viet bai | soan bai | tao bai | viet blog | write post | write article => post / create write
wordpress => wp wordpress
woocommerce | woo => wc woocommerce
trang web | website | web site => website site web page
trang | page => page
danh muc | chuyen muc | category => category
the tag | gan the | tag | nhan dan | label => tag label
# marketing
quang cao | ads | advert | advertising => ad ads campaign
chien dich | campaign => campaign
pheu | funnel => funnel
khoa hoc | course => course
bai hoc | lecture | lesson => lecture
tu dong | tu dong hoa | automation | workflow => automation workflow rule
tu khoa | keyword => keyword
tu choi | bi chan | vi pham | disapproved | issue | issues => issue disapproved status problem
# web, files, accounts
chup man hinh | screenshot | anh chup => screenshot
trinh duyet | browser => browser
mo trang | vao trang | truy cap | navigate | open url => navigate browser
bam | click => click
dien form | dien bieu mau | form => form fill
tim tren web | tim kiem web | tren mang | internet | google search | web search => web search
duong link | lien ket | url | link => url fetch link
bang tinh | spreadsheet | sheet | excel => sheet spreadsheet
dong | row | rows => row
cot | column => column
cell | o tinh => cell
bieu do | chart => chart
ten mien | domain | dns => domain dns
hosting | may chu | server | vps => hosting server
tai khoan | account | accounts => account
ket noi | nguon | connection | connector | source => connection source
ky nang | skill | skills => skill
lich | calendar | cuoc hen | appointment | event => calendar event
cai dat | thiet lap | setting | settings | config => setting config
nguoi dung | user => user
webhook => webhook
xuat file | export => export
# actions
xem | doc | lay | kiem tra | get | read | fetch | show | view | check => get read fetch show view
liet ke | danh sach | tat ca | list | all => list
tim | tim kiem | tra cuu | search | find | lookup => search find
tao | them | tao moi | create | add | new => create add
sua | cap nhat | doi | chinh | update | edit | change | modify => update edit
xoa | go | huy | delete | remove | cancel => delete remove cancel
gui | send => send
nap | dung | su dung | load | use => use load
ghi | ghi them | ghi vao | write | append | insert => write add update append
chia se | share => share
tai len | upload => upload
tai ve | tai xuong | download => download
phan tich | analyze | analyse => analyze analytic
so sanh | compare => compare
dang ky | subscribe | sign up => subscribe
theo ten | bang ten | by name => name
"""


def _build_concepts():
    """phrase -> (group of synonyms, ...). A phrase listed on several lines gets every group."""
    table: dict = {}
    for spellings, meaning in _table_rows(_CONCEPT_TABLE):
        groups = tuple(
            tuple(dict.fromkeys(stem(word) for word in part.split()))
            for part in meaning.split('/')
            if part.strip()
        )
        for spelling in spellings.split('|'):
            phrase = ' '.join(stem(word) for word in fold(spelling).split())
            if phrase:
                table[phrase] = table.get(phrase, ()) + groups
    return table


CONCEPTS = _build_concepts()
_MAX_PHRASE = max(len(phrase.split()) for phrase in CONCEPTS)

# Words that carry no intent (time, filler, pronouns) in both languages, folded and stemmed.
_STOP_TEXT = (
    'hom nay hom qua ngay mai tuan nay tuan truoc thang nay thang truoc nam nay ngay tuan thang '
    'nam gio phut cua cho cac nhung trong ngoai tren duoi vao ra tu den ve voi va hoac la co '
    'khong duoc nao dang da se len xuong bang theo nay kia do mot hai ba toi anh em minh chi ban '
    'giup hay nhe di thi ma nhu rat qua can muon dung cai con nguoi viec gi sao the nao bao nhieu '
    'the a an of for to in on at by with and or is are be this that these last next today '
    'yesterday tomorrow week month year day days hour please me my our your it its from into about'
)
_STOP = {stem(word) for word in fold(_STOP_TEXT).split()}

# The meta tools themselves are never a search result.
META = {'naota_search_tools', 'naota_run_tool'}


def _longest_phrase_at(tokens: list, start: int):
    """(length, phrase) of the longest concept phrase starting at `start`, or None."""
    for size in range(min(_MAX_PHRASE, len(tokens) - start), 0, -1):
        phrase = ' '.join(tokens[start : start + size])
        if phrase in CONCEPTS:
            return size, phrase
    return None


def parse_query(query: str):
    """(groups, source_words).

    groups: one tuple per thing asked for. The words of a tuple are alternatives (synonyms): a
    tool scores for the best of them rather than for each, so a long description that says
    both "create" and "add" does not count the request twice.
    source_words: the words that might name a source, meaning words outside every concept
    phrase plus concepts of a single word ("ads", "website", "sheet"). Syllables of a longer
    phrase never name a source, so the "thu" of "doanh thu" cannot select the account "Ngọc Thu"."""
    tokens = [stem(token) for token in _SPLIT_RE.split(fold(query)) if token]
    groups, loose = [], []
    at = 0
    while at < len(tokens):
        found = _longest_phrase_at(tokens, at)
        if found is None:
            token = tokens[at]
            at += 1
            if len(token) >= 2 and token not in _STOP and not token.isdigit():
                loose.append(token)
                groups.append((token,))
            continue
        size, phrase = found
        expanded = [list(group) for group in CONCEPTS[phrase]]
        first = expanded[0]
        if size > 1:
            # Keep the phrase's own words as alternatives of the first group: local plugins often
            # describe themselves in Vietnamese, and "doanh thu" must still reach a description
            # saying "doanh thu". As alternatives they never count twice or name a source.
            first.extend(
                token for token in tokens[at : at + size] if len(token) >= 2 and token not in first
            )
        elif len(phrase) >= 3:
            # A one-word concept a tool may carry verbatim ("order", "ads") also counts as itself.
            if all(phrase not in group for group in expanded):
                first.append(phrase)
            loose.append(phrase)
        groups.extend(tuple(group) for group in expanded)
        at += size
    # Each word counts once: "viet bai blog" says post twice ("bai", "blog") but wants one post.
    used: set = set()
    distinct = []
    for group in groups:
        fresh = tuple(word for word in group if word not in used)
        if fresh:
            used.update(fresh)
            distinct.append(fresh)
    return distinct, loose


# ---------------------------------------------------------------- the index

_K1 = 1.2
_B = 0.75
# A named source with at most this many distinct tools is listed whole after its hits, so a
# request naming a small source never misses its tool whatever words it used.
_SMALL_SCOPE = 16
# Boost for the tools of a source hinted by a word only its descriptions use ("wordpress") when
# the request contains that word but names no source outright.
_KEYWORD_BOOST = 1.3
# Flat bonus for a word in the tool's own name; the description adds at most 2.2.
_W_NAME = 2.0
# Only the head of a description says what the tool does; the rest is argument detail.
_DESC_HEAD = 1500


def _is_email(s: str) -> bool:
    return '@' in str(s or '')


def _tool_part(fn) -> str:
    """The tool part of a hub function name ("ns__tool" -> "tool")."""
    return str(fn or '').split('__')[-1]


def _no_hits(**extra) -> dict:
    return {'hits': [], 'scope': [], 'browse': False, 'other': [], **extra}


class Index:
    """BM25 over one pool, built once per pool and reused by every search of it."""

    def __init__(self, pool, source_desc=None):
        # A meta tool may arrive with a source prefix ("naota__naota_search_tools").
        self.pool = [tool for tool in pool if _tool_part(tool.get('fn')) not in META]
        source_desc = source_desc or {}
        self.docs = []
        self.sources = {}  # namespace -> {"words", "label", "desc", "keys"}
        doc_freq: Counter = Counter()
        sizes = []
        for tool in self.pool:
            doc = self._document(tool)
            self.docs.append(doc)
            _tool, in_name, in_desc, ns = doc
            doc_freq.update(set(in_name) | set(in_desc))
            sizes.append(sum(in_name.values()) + sum(in_desc.values()))
            if ns not in self.sources:
                self.sources[ns] = self._source_entry(tool, ns, source_desc)
        self.n = max(1, len(self.docs))
        self.avg_len = sum(sizes) / len(sizes) if sizes else 1.0
        self.idf = {
            word: math.log(1 + (self.n - count + 0.5) / (count + 0.5))
            for word, count in doc_freq.items()
        }
        # Words naming a source, and how many sources share each ("zalo" names three accounts).
        self.source_df = Counter(word for src in self.sources.values() for word in src['words'])
        self.vocab = set(doc_freq) | set(self.source_df)
        self._mark_keywords(doc_freq)
        self.gateways = self._find_gateways(source_desc)

    @staticmethod
    def _document(tool):
        """(tool, name word counts, description word counts, namespace)."""
        ns = str(tool.get('namespace') or tool.get('server') or '')
        in_name = Counter(words(str(tool.get('name') or tool.get('fn') or '')))
        # fn may carry a shortened namespace prefix; its tool part repeats the name.
        for word in words(_tool_part(tool.get('fn'))):
            in_name.setdefault(word, 1)
        in_desc = Counter(words(str(tool.get('description') or '')[:_DESC_HEAD]))
        return tool, in_name, in_desc, ns

    @staticmethod
    def _source_entry(tool, ns, source_desc):
        label = str(tool.get('label') or '')
        named_by = set(words(ns.replace('-', ' ')))
        # An email address as label names nobody the owner would type.
        if label and not _is_email(label):
            named_by |= set(words(label))
        about = source_desc.get(ns) or tool.get('group_desc') or ''
        return {'words': named_by, 'label': label or ns, 'desc': set(words(about))}

    def _mark_keywords(self, doc_freq):
        """Words that mark a source without naming it: in at least 40% of its tools (3 or more)
        and almost nowhere else."""
        tools_in: Counter = Counter()
        word_in: dict = defaultdict(Counter)
        for _tool, in_name, in_desc, ns in self.docs:
            tools_in[ns] += 1
            word_in[ns].update(set(in_name) | set(in_desc))
        for ns, counts in word_in.items():
            self.sources[ns]['keys'] = {
                word
                for word, count in counts.items()
                if count >= 3
                and count >= 0.4 * tools_in[ns]
                and count >= 0.8 * doc_freq[word]
                and word not in _STOP
                and len(word) >= 3
            }

    def _find_gateways(self, source_desc):
        """Gateways (Composio...): sources reached through the apps behind them."""
        members: dict = defaultdict(list)
        for tool, _in_name, _in_desc, ns in self.docs:
            members[ns].append(tool)
        found = {}
        for ns, tools in members.items():
            info = gateway_info(tools, source_desc.get(ns) or '')
            if info:
                found[ns] = info
        return found

    # ---------- scoring ----------

    def _tool_score(self, doc, groups):
        """(score, groups matched). Each group scores its best word: idf x (a flat bonus when the
        word is in the tool's own name + saturated BM25 over the description). The bonus is flat on
        purpose: under BM25 saturation a word repeated through a long description would otherwise
        outweigh the name."""
        _tool, in_name, in_desc, _ns = doc
        length = sum(in_desc.values())
        norm = _K1 * (1 - _B + _B * length / self.avg_len)
        total, matched = 0.0, 0
        for alternatives in groups:
            best = 0.0
            for word in alternatives:
                weight = self.idf.get(word)
                if not weight:
                    continue
                freq = in_desc.get(word, 0)
                body = freq * (_K1 + 1) / (freq + norm) if freq else 0.0
                bonus = _W_NAME if word in in_name else 0.0
                best = max(best, weight * (bonus + body))
            if best:
                matched += 1
                total += best
        return total, matched

    def named_sources(self, loose):
        """Namespaces the request names, best first: {ns: score}. A word shared by many sources
        ("google") counts for less than one naming a single source ("ads"), and a word that also
        fills many tool descriptions counts for little."""
        scores = {}
        for ns, src in self.sources.items():
            score = sum(1.0 / self.source_df[word] for word in loose if word in src['words'])
            if score:
                scores[ns] = score
        if not scores:
            return {}
        top = max(scores.values())
        return {ns: score for ns, score in scores.items() if score >= top - 1e-9}

    def _correct(self, loose):
        """Spelling-corrected words of the request ("zlao" -> "zalo"), only those that changed."""
        vocab = sorted(self.vocab)
        fixed = {}
        for word in loose:
            if len(word) < 4 or word in self.vocab:
                continue
            close = difflib.get_close_matches(word, vocab, n=1, cutoff=0.8)
            if close:
                fixed[word] = close[0]
        return fixed

    def gateways_for(self, query: str, scope=()):
        """Gateways that reach what the request asks for: [{"ns", "tool", "apps", "connected",
        "named"}].

        named=True: the request names an app the gateway reaches ("gmail", "notion"), so the
        gateway's search tool is the way in. named=False: the request concerns something one of
        the gateway's CONNECTED apps does ("đọc email" with Gmail connected) and names no source
        of the pool; it is offered beside the hits, not above them."""
        if not self.gateways:
            return []
        reachable = {app for info in self.gateways.values() for app in info['connected']}
        named = apps_in(query, reachable)
        found = []
        for ns, info in self.gateways.items():
            apps = [app for app in named if _covers(info, app)]
            if apps:
                connected = [app for app in apps if app in info['connected']]
                entry = {'ns': ns, 'tool': info['tool'], 'apps': apps}
                found.append(dict(entry, connected=connected, named=True))
                continue
            if named or scope:
                continue
            related = related_apps(query, info['connected'])
            if related:
                entry = {'ns': ns, 'tool': info['tool'], 'apps': related}
                found.append(dict(entry, connected=related, named=False))
        return found

    def search(self, query: str):
        """The ranked answer to one request: dict(hits=[(tool, score)], scope=[ns], browse=bool,
        other=[...], via=[gateway]). hits are in-scope tools matching the request; browse=True
        means the request only named a source, so hits are that source's tools in their own
        order; other holds clearly better matches outside the scope; via lists gateways
        (Composio...) whose hidden tools reach what was asked (see gateways_for)."""
        result = self._search(query)
        text = str(query or '').strip()
        exact = bool(result['hits']) and result['hits'][0][1] >= 100.0
        if not text or exact:
            result.setdefault('via', [])
            return result
        direct = [ns for ns in result['scope'] if ns not in self.gateways]
        via = self.gateways_for(text, direct)
        result['via'] = via
        named = [gate for gate in via if gate['named']]
        if named and not direct:
            # The app lives only behind a gateway: its search tool goes first. Whatever else
            # matched stays below, since no other source carries the app that was named.
            lead = (result['hits'][0][1] if result['hits'] else 1.0) + 1.0
            front = [(gate['tool'], lead) for gate in named]
            placed = {id(tool) for tool, _score in front}
            result['hits'] = front + [hit for hit in result['hits'] if id(hit[0]) not in placed]
            result['browse'] = False
            result['scope'] = [gate['ns'] for gate in named]
        return result

    def _tools_of(self, scope):
        return [doc[0] for doc in self.docs if doc[3] in scope]

    def _search(self, query: str):
        text = str(query or '').strip()
        if not text:
            return _no_hits()
        # Asked for by exact name (full fn, or the bare tool name): those alone answer it.
        wanted = text.lower()
        exact = [
            tool
            for tool, _in_name, _in_desc, _ns in self.docs
            if wanted in (str(tool.get('fn') or '').lower(), str(tool.get('name') or '').lower())
        ]
        if exact:
            return _no_hits(hits=[(tool, 100.0) for tool in exact])

        groups, loose = parse_query(text)
        scope = self.named_sources(loose)
        if not scope:
            fixed = self._correct(loose)
            if fixed:
                loose = [fixed.get(word, word) for word in loose]
                groups = [tuple(fixed.get(word, word) for word in group) for group in groups]
                scope = self.named_sources(loose)
        # Words that only named the source score no tool: "zalo" is in every Zalo tool and says
        # nothing about which one is wanted.
        naming: set = set()
        for ns in scope:
            naming |= self.sources[ns]['words']
        tool_groups = []
        for group in groups:
            kept = tuple(word for word in group if word not in naming)
            if kept:
                tool_groups.append(kept)

        hinted = set()
        if not scope:
            asked = set(loose)
            hinted = {ns for ns, src in self.sources.items() if asked & src.get('keys', set())}
        ranked = []
        for doc in self.docs:
            score, matched = self._tool_score(doc, tool_groups) if tool_groups else (0.0, 0)
            if score > 0:
                if doc[3] in hinted:
                    score *= _KEYWORD_BOOST
                ranked.append((score, matched, doc))
        ranked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)

        if scope:
            return self._scoped(scope, ranked)
        hits = [(doc[0], score) for score, _matched, doc in ranked]
        if not hits and groups:
            listing = self._by_source_description(groups)
            if listing:
                return listing
        return _no_hits(hits=_cut(hits))

    def _scoped(self, scope, ranked):
        inside = [(doc[0], score) for score, _matched, doc in ranked if doc[3] in scope]
        if not inside:
            # The request named a source and nothing that matches it: show what the source has.
            listing = [(tool, 0.0) for tool in self._tools_of(scope)]
            return _no_hits(hits=listing, scope=list(scope), browse=True)
        bar = inside[0][1] * 1.25
        other = [
            (doc[0], score)
            for score, _matched, doc in ranked
            if doc[3] not in scope and score > bar
        ][:3]
        hits = _cut(inside)
        rest = []
        members = self._tools_of(scope)
        if len({group_key(tool) for tool in members}) <= _SMALL_SCOPE:
            shown = {id(tool) for tool, _score in hits}
            rest = [(tool, 0.0) for tool in members if id(tool) not in shown]
        return {'hits': hits, 'scope': list(scope), 'browse': False, 'other': other, 'rest': rest}

    def _by_source_description(self, groups):
        """No tool matched: a source's own description may know the words ("doanh thu" for a POS).
        Lists the sources that match the most groups, or returns None."""
        counts = {}
        for ns, src in self.sources.items():
            count = sum(1 for group in groups if any(word in src['desc'] for word in group))
            if count:
                counts[ns] = count
        if not counts:
            return None
        most = max(counts.values())
        scope = [ns for ns, count in counts.items() if count == most]
        listing = [(tool, 0.0) for tool in self._tools_of(scope)]
        return _no_hits(hits=listing, scope=scope, browse=True)


# ---------------------------------------------------------------- gateways

# Composio (and Rube, Zapier, Pipedream...) lists only a few meta tools: a search, an executor,
# a connection manager. The app tools behind them (GMAIL_SEND_EMAIL, NOTION_CREATE_PAGE,
# SLACK_SEND_MESSAGE...) never reach the tool list, so the index had nothing to match "gmail" or
# "notion" against: the request went to whatever else mentioned "email" (Resend, Zalo) and the
# model decided the app was not connected (owner report 2026-11-23). A gateway is therefore
# matched by the APPS it reaches rather than by its own tool text.
#
# Each line: app id as gateways spell it = names people type, "|" between them => words of what
# the app is for. Only proper names go on the left; a generic word ("sheet", "lich") is a concept
# and reaches the app through the words on the right.
_APP_TABLE = """
gmail = gmail => email mail
googlecalendar = google calendar | googlecalendar | gcal | lich google => calendar event
googledrive = google drive | googledrive | gdrive => file document drive
googlesheets = google sheets | google sheet | googlesheets | gsheet | gsheets => sheet spreadsheet
googledocs = google docs | google doc | googledocs | gdoc => document
googleslides = google slides | googleslides => slide presentation
google_analytics = google analytics | googleanalytics | ga4 => traffic pageview
google_search_console = google search console | search console => seo impression
google_maps = google maps | google map | googlemaps => map place
googleads = google ads | googleads => ad ads campaign
youtube = youtube => video
notion = notion => note database
slack = slack => channel
discord = discord => channel
microsoft_teams = microsoft teams | ms teams => meeting
outlook = outlook => email mail
onedrive = onedrive | one drive => file
share_point = sharepoint | share point => file document
github = github => issue repository
gitlab = gitlab => issue repository
linear = linear => issue
jira = jira => issue ticket
trello = trello => card board
asana = asana => task project
clickup = clickup => task
airtable = airtable => record
hubspot = hubspot => crm deal
salesforce = salesforce => crm deal
zendesk = zendesk => ticket
intercom = intercom => ticket
twitter = twitter | tweet => tweet
instagram = instagram | insta => reel
facebook = facebook | fb => fanpage
metaads = meta ads | facebook ads | fb ads => ad ads campaign
linkedin = linkedin => post
tiktok = tiktok => video
pinterest = pinterest => pin
shopify = shopify => order product
stripe = stripe => payment
mailchimp = mailchimp => newsletter
calendly = calendly => booking
zoom = zoom => meeting
dropbox = dropbox => file
figma = figma => design
canva = canva => design
whatsapp = whatsapp => message
telegram = telegram => message
ahrefs = ahrefs => backlink seo
wordpress = wordpress => post blog
webflow = webflow => page
supabase = supabase => database
"""

# Sources that are gateways by name, for a connector whose tools Naota never sees (a claude.ai
# account connector).
GATEWAY_NAMES = {'composio', 'rube', 'zapier', 'pipedream'}

# A tool searching a hidden tool set: COMPOSIO_SEARCH_TOOLS, RUBE_SEARCH_TOOLS, search_tools,
# get_more_tools.
_GATEWAY_TOOL_RE = re.compile(
    r'(?:^|_)(?:search|find|discover|get_more|list_available)_?tools?$', re.IGNORECASE
)
# "Composio connects 500+ apps": a gateway reaching any app, not only those its text names.
_UNIVERSAL_RE = re.compile(
    r'\b\d{3,}\s*\+?\s*(?:apps|integrations|toolkits|services)\b', re.IGNORECASE
)
# "User has manually connected the apps: gmail, googlecalendar, ...": what is really connected.
_CONNECTED_RE = re.compile(
    r'connected\s+(?:the\s+)?(?:apps|toolkits|accounts)\s*:\s*([^\n.]+)', re.IGNORECASE
)


def _compact(text: str) -> str:
    return ''.join(words(text))


def _build_apps():
    apps = {}
    for left, purpose in _table_rows(_APP_TABLE):
        app, names = (part.strip() for part in left.split('=', 1))
        aliases = [tuple(words(name)) for name in names.split('|') if words(name)]
        apps[app] = {
            'aliases': aliases,
            'compact': {''.join(alias) for alias in aliases} | {_compact(app)},
            'words': {stem(word) for word in purpose.split()},
        }
    return apps


APPS = _build_apps()
_APP_BY_COMPACT = {spelling: app for app, entry in APPS.items() for spelling in entry['compact']}


def app_id(slug: str) -> str:
    """Canonical id of an app however a gateway spells it ("googlecalendar", "google_calendar",
    "Google Calendar"); an unknown app keeps its own slug minus a trailing "_mcp"."""
    bare = re.sub(r'[_\s-]*mcp$', '', fold(str(slug or '')).strip())
    return _APP_BY_COMPACT.get(_compact(bare), bare.replace(' ', '_'))


def _app_aliases(aid: str):
    """(aliases as word tuples, compact spellings) of an app, known or not."""
    known = APPS.get(aid)
    if known:
        return known['aliases'], known['compact']
    own = tuple(words(aid.replace('_', ' ')))
    if not own:
        return [], set()
    return [own], {''.join(own)}


def _has_run(tokens: list, run: tuple) -> bool:
    size = len(run)
    return bool(size) and any(
        tuple(tokens[start : start + size]) == run for start in range(len(tokens) - size + 1)
    )


def apps_in(text: str, candidates=None):
    """App ids named in `text`, in table order then candidates. candidates: app ids to look for
    beyond the table."""
    tokens = words(text)
    if not tokens:
        return []
    present = set(tokens)
    extra = [app for app in (candidates or ()) if app not in APPS]
    named = []
    for app in [*APPS, *extra]:
        aliases, compact = _app_aliases(app)
        if any(spelling in present for spelling in compact) or any(
            _has_run(tokens, alias) for alias in aliases
        ):
            named.append(app)
    return named


def gateway_info(tools, extra_desc=''):
    """{"tool": search tool, "connected": [app ids], "listed": [app ids], "universal": bool} when
    these tools (one source) form a gateway, else None. connected: apps the account really
    connected, read from the search tool's own description; listed: apps the descriptions name as
    reachable."""
    search_tool = None
    for tool in tools:
        if _GATEWAY_TOOL_RE.search(_tool_part(tool.get('name') or tool.get('fn'))):
            search_tool = tool
            break
    if search_tool is None:
        return None
    described = [str(tool.get('description') or '') for tool in tools]
    text = ' '.join(described) + ' ' + str(extra_desc or '')
    connected = []
    for found in _CONNECTED_RE.finditer(text):
        for piece in found.group(1).split(','):
            app = app_id(piece)
            if app and app not in connected:
                connected.append(app)
    return {
        'tool': search_tool,
        'connected': connected,
        'listed': apps_in(text),
        'universal': bool(_UNIVERSAL_RE.search(text)),
    }


def _covers(gw, aid):
    if aid in gw['connected'] or aid in gw['listed']:
        return True
    return gw['universal'] and aid in APPS


def query_words(query: str):
    """Every word a request asks for, concepts expanded: "đọc email" -> {email, mail, message,
    get, read...}."""
    groups, loose = parse_query(query)
    asked = set(loose)
    for group in groups:
        asked.update(group)
    return asked


def related_apps(query: str, app_ids):
    """Apps of `app_ids` the request is about without naming them ("đọc email" -> gmail, "lịch
    hôm nay" -> googlecalendar), judged by what each app is for."""
    asked = query_words(query)
    return [app for app in app_ids if app in APPS and APPS[app]['words'] & asked]


def _cut(hits):
    """Drop the long tail: a hit under a quarter of the best was only there because of room."""
    if not hits:
        return hits
    floor = hits[0][1] / 4
    return [hit for hit in hits if hit[1] >= floor]


# ---------------------------------------------------------------- identical tools of several accounts


def group_key(t):
    return str(t.get('name') or ''), str(t.get('description') or '')[:400]


def group_hits(hits):
    """[(tool, score)] -> [[tool, ...]] in order: tools sharing name and description across
    accounts become one group led by the best ranked of them."""
    grouped: dict = {}
    for tool, _score in hits:
        grouped.setdefault(group_key(tool), []).append(tool)
    return list(grouped.values())


def suggest_names(name: str, fns, labels=None, limit=5):
    """Tool names close to one that does not exist, for naota_run_tool. The tool part of the name
    is matched first ("zalo_get_history" -> every account's "<ns>__zalo_get_history"), then the
    spelling."""
    wanted = str(name or '').strip()
    if not wanted:
        return []
    tail = wanted.split('__')[-1].lower()
    by_tail: dict = defaultdict(list)
    for fn in fns:
        by_tail[fn.lower().split('__')[-1]].append(fn)
    if by_tail.get(tail):
        return by_tail[tail][:limit]
    close = difflib.get_close_matches(wanted, list(fns), n=limit, cutoff=0.6)
    if close:
        return close
    similar = []
    for near in difflib.get_close_matches(tail, list(by_tail), n=limit, cutoff=0.6):
        similar.extend(by_tail[near])
    return similar[:limit]
