"""English word lists for the language gates, written to match what `vi.py` covers.

This is not a translation of the Vietnamese file. It closes the gaps measured while English was
only half served, for example:

    "summarize my orders"           slipped onto the shortcut: `summarize` hit ALLOW and DENY
                                    had no "orders", so the model invented order numbers
    "how much did we make in july"  slipped too: no "revenue", no "today"
    "remind me tomorrow at 7am"     stayed out only by luck (`intent_uncertain`), not because a
                                    DENY rule caught it

How the lists are tuned:
- DENY must cover every concept the Vietnamese DENY covers, even where English uses unrelated
  words. One missing word lets a question that needs real data take the tool-less path, and the
  answer comes back with made-up figures.
- ALLOW is kept narrow for the same reason. When unsure, leave a word out: landing in
  `intent_uncertain` only costs some extra tokens.

The regex text is assembled from plain phrase lists by `_alts` and `_words`, so each list reads
as data; the compiled patterns are exactly the ones the gates were measured with.
"""

import re


def _alts(*options: str) -> str:
    """Regex alternation of the given fragments, without a surrounding group."""
    return '|'.join(options)


def _words(*options: str) -> str:
    """The fragments as one captured group with a word boundary on each side."""
    return r'\b(' + _alts(*options) + r')\b'


# Business nouns count as a data question only after a possessive or a definite word, with at
# most ONE word in between: "my pending orders" and "our monthly revenue" are caught, while
# "what is a sales funnel" and "the difference between revenue and profit" (pure concepts, which
# the Vietnamese gate also lets through) are not. Widening the gap to two words would block that
# second sentence; dropping it entirely would let "my pending orders" escape.
_OWNED_FIGURES = (
    r'(?:my|our|the|this|last|total)\s+(?:\w+\s+)?(?:'
    + _alts(
        'revenue',
        'sales',
        'orders?',
        'invoices?',
        'refunds?',
        'inventory',
        'stock',
        'profit',
        'margin',
        'expenses',
        'spend',
        'customers?',
    )
    + r')\b'
)

_TIME_WORDS = (
    'today',
    'yesterday',
    'tomorrow',
    'now',
    'right now',
    'current',
    'currently',
    'latest',
    'recent',
    'this week',
    'this month',
    'this quarter',
    'this year',
    'last week',
    'last month',
    'last quarter',
    'so far',
    'to date',
    'year to date',
    'ytd',
    'mtd',
)

_STOCK_AND_COUNTS = (
    r'\border count\b',
    r'\bin stock\b',
    r'\bout of stock\b',
    r'\bstock level\b',
    'how much did',
    'how many did',
    'how much have',
    'how many have',
)

_OUTSIDE_FEEDS = (
    'weather',
    'news',
    'stock price',
    'share price',
    'exchange rate',
    'gold price',
    'my email',
    'my inbox',
    'my calendar',
    'my schedule',
    'my messages',
    'unread',
)

_LEADING_FILLER = (
    r'^('
    + _alts('ok', 'okay', 'alright', 'right', 'sure', 'yes', 'yeah', 'yep', 'then', 'and', 'so')
    + r')\s*[,.!:;]'
)

_SHORT_FOLLOW_UP = (
    r'^('
    + _alts('ok', 'okay', 'alright', 'sure', 'then')
    + r')\s+('
    + _alts('write', 'do', 'make', 'draft', 'translate', 'summarize', 'summarise', 'continue')
    + r')\b'
)

DENY = (
    (
        'attachment',
        re.compile(
            _words(
                'file',
                'files',
                'attachment',
                'attached',
                'document',
                'doc',
                'pdf',
                'spreadsheet',
                'image',
                'photo',
                'screenshot',
                'uploaded',
                'i uploaded',
                'the document i',
                'this image',
                'this file',
            )
        ),
    ),
    ('url_reference', re.compile(r'(' + _alts(r'https?://', r'www\.') + ')')),
    (
        'live_data',
        re.compile(_words(*_TIME_WORDS, _OWNED_FIGURES, *_STOCK_AND_COUNTS, *_OUTSIDE_FEEDS)),
    ),
    (
        'external_source',
        re.compile(
            _words(
                'web',
                'internet',
                'google',
                'drive',
                'gmail',
                'calendar',
                'github',
                'repository',
                'repo',
                'database',
                'api',
                'mcp',
                'tool',
                'tools',
                'vault',
                'obsidian',
                'slack',
                'notion',
                'airtable',
                'facebook',
                'instagram',
                'tiktok',
                'zalo',
                'telegram',
                'shopify',
                'stripe',
                'pos',
            )
        ),
    ),
    # Mirror of the Vietnamese `naota_asset`: the message points at the brain itself or at what
    # Naota can do. On the shortcut it would get a refusal from a brain that has all of it.
    (
        'naota_asset',
        re.compile(
            _words(
                'workflows?',
                'skills?',
                'agents?',
                'plugins?',
                'kanban',
                'second brain',
                'brain',
                'wiki',
                'my notes',
                'the notes',
                'project data',
                'my project',
                'my data',
                'our data',
            )
        ),
    ),
    (
        'side_effect',
        re.compile(
            _words(
                'send',
                'email him',
                'email her',
                'email them',
                'message',
                'text them',
                'delete',
                'remove',
                'cancel',
                'create',
                'add a',
                'book',
                'schedule',
                'remind me',
                'set a reminder',
                'set up a',
                'upload',
                'publish',
                'post to',
                'post it',
                'update the',
                'edit the',
                'change the',
                'rename',
                'move the',
                'save (it |this )?to',
                'write to',
                'make a note',
                'add to my',
            )
        ),
    ),
    (
        'conversation_state',
        re.compile(
            _words(
                'previously',
                'earlier',
                'last time',
                'before',
                'we discussed',
                'you said',
                'i said',
                'you told me',
                'do you remember',
                'remember',
                'memory',
                'my last message',
                'this conversation',
                'as i mentioned',
                'like i said',
                'that one',
                'the same',
                'continue',
                'carry on',
                'go on',
                'keep going',
            )
        ),
    ),
    (
        'agentic',
        re.compile(
            _words(
                'execute',
                'run',
                'check my',
                'check the',
                'look up',
                'search for',
                'find my',
                'find the',
                'fetch',
                'open my',
                'pull up',
                'go through',
                'review my',
                'analyze my',
                'analyse my',
            )
        ),
    ),
    # Messages whose meaning sits in the previous turn. "continue" and "go on" are already in
    # `conversation_state`; this catches a filler opener plus a short order ("ok, write it then").
    (
        'continuation',
        re.compile(
            _alts(
                _LEADING_FILLER,
                _SHORT_FOLLOW_UP,
                _words('do it', 'write it', 'make it', 'go ahead', 'then write', 'then do'),
            )
        ),
    ),
)

ALLOW = (
    (
        'conversation',
        re.compile(
            r'^('
            + _alts('hello', 'hi', 'hey', 'thanks', 'thank you', 'good morning', 'good evening')
            + r')\b'
        ),
    ),
    # A bare "what is" opens almost every English question, data questions included ("what is my
    # best selling product" once took the shortcut and got invented numbers). It is still
    # accepted here without an article, because "what is machine learning" is self-contained and
    # very common, and the Vietnamese "... là gì" already takes the shortcut. That is safe only
    # because DENY runs first (fast_path_runtime.classify): "what is my current revenue" or
    # "what is in my inbox" are stopped by live_data / external_source before reaching ALLOW.
    (
        'explanation',
        re.compile(
            _words(
                r'what is\b',
                r'what are\b',
                r"what'?s\b",
                r'what does .{0,30}\bmean\b',
                'explain',
                'why is',
                'why do',
                'why does',
                'how does',
                'definition',
                'concept',
                'difference between',
                'meaning of',
                'stands for',
            )
        ),
    ),
    (
        'writing',
        re.compile(
            _words(
                'rewrite',
                'reword',
                'draft',
                'headline',
                'tagline',
                'brainstorm',
                'outline',
                'name ideas',
                'come up with',
                'suggest some',
                'give me ideas',
            )
        ),
    ),
    # "paraphrase" and "simplify" are left out on purpose: they nearly always point back at the
    # previous answer ("paraphrase that for me"), and the shortcut never reads history.
    ('transform', re.compile(_words('translate', 'shorten', 'make it shorter'))),
    (
        'reasoning',
        re.compile(
            _words(
                'calculate',
                'compute',
                'solve',
                'pros and cons',
                'trade[- ]?offs?',
                'compare these',
                'which is better',
            )
        ),
    ),
)

STATE_REF = re.compile(
    _words(
        'previously',
        'earlier',
        'last time',
        'before',
        'remember',
        'that one',
        'the same',
        'same as before',
        'you said',
        'i said',
        'as mentioned',
        'continue',
        'carry on',
    )
)

WRITE_INTENT = re.compile(
    _words(
        'send',
        'email',
        'message',
        'delete',
        'remove',
        'cancel',
        'create',
        'make',
        'add',
        'update',
        'edit',
        'change',
        'rename',
        'move',
        'publish',
        'post',
        'upload',
        'book',
        'schedule',
        'remind',
        'save',
        'write',
        'set up',
        'set a',
    )
)

ACTION_VERBS = (
    '(?:'
    + _alts(
        'sent',
        'send',
        'deleted',
        'delete',
        'removed',
        'remove',
        'created',
        'create',
        'updated',
        'update',
        'published',
        'publish',
        'posted',
        'post',
        'booked',
        'book',
        'scheduled',
        'schedule',
        'uploaded',
        'upload',
        'saved',
        'save',
        'emailed',
        'email',
        'messaged',
        'message',
        'added',
        'add',
        'cancelled',
        'canceled',
        'cancel',
    )
    + ')'
)

# Helper words between the subject and the verb, allowed to REPEAT up to three times. An earlier
# version accepted a single optional slot, which caught "I have created" and "I already sent" but
# missed "I have already sent the report", the most natural phrasing. This gate exists to catch
# Naota claiming work it never did, so a miss disables it without a sound. Vietnamese rarely
# stacks these words, which is why the hole only existed in English.
_AUXILIARIES = r'(?:(?:have|has|had|just|already|now|successfully)\s+){0,3}'

_PASSIVE_DONE = (
    r'\b(?:was|were|has been|have been)\s+(?:'
    + _alts(
        'sent',
        'deleted',
        'removed',
        'created',
        'updated',
        'published',
        'posted',
        'booked',
        'scheduled',
        'uploaded',
        'saved',
        'cancelled',
        'canceled',
    )
    + r')\b'
)

_CLAIMS = [
    rf'\b{subject}\s+' + _AUXILIARIES + ACTION_VERBS + r'\b'
    for subject in ('i', "i've", 'we', 'naota')
]

FALSE_ACTION = re.compile(
    '(?i)(?:'
    + _alts(
        *_CLAIMS,
        r'\bsuccessfully\s+' + ACTION_VERBS + r'\b',
        _PASSIVE_DONE,
        r'(?:^|[.!?\n]\s*)(?:done|all set|all done)\b',
        r'\b' + ACTION_VERBS + r'\s+(?:it |them |that )?successfully\b',
    )
    + ')'
)

_NUMBER_WITH_UNIT = (
    r'\d[\d.,]*\s*(?:'
    + _alts(
        '%',
        'percent',
        r'\$',
        'usd',
        'eur',
        'gbp',
        r'k\b',
        r'm\b',
        r'bn\b',
        'million',
        'billion',
        'orders?',
        'customers?',
        'visits?',
        'clicks?',
        'users?',
        'hours?',
        'hrs?',
        'minutes?',
        'mins?',
        'days?',
    )
    + ')'
)

_MONEY_WORD_THEN_NUMBER = (
    '(?:'
    + _alts('revenue', 'sales', 'profit', 'margin', 'cost', 'costs', 'expenses', 'total', 'spend')
    + r')\s*(?:is|was|:)?\s*[\$]?\d'
)

QUANTITATIVE = re.compile(
    '(?i)(?:' + _alts(_NUMBER_WITH_UNIT, _MONEY_WORD_THEN_NUMBER, r'[\$]\s*\d') + ')'
)

CAPABILITY_DENIAL = (
    'i do not have access to tools',
    "i don't have access to tools",
    'no tools available',
    "i don't have any tools",
    'i cannot access tools',
    "i'm not able to access",
    'i am unable to access',
)

# "I'll", "I will", "we'll", "we will" (also the "i wi ll" spelling the old pattern tolerated).
_WE_WILL = r"(i(?:'| wi)?ll|i will|we(?:'| wi)?ll|we will)"

PROMISE = (
    (
        'get_back_to_you',
        re.compile(
            r'\b'
            + _WE_WILL
            + r'\s+('
            + _alts(
                'get back to you',
                'report back',
                'update you',
                'let you know',
                'keep you posted',
                'follow up',
                'circle back',
                'come back to you',
            )
            + r')\b'
        ),
    ),
    (
        'checking_will_report',
        re.compile(
            r"\b(i(?:'|)m|i am|we(?:'|)re|we are)\s+("
            + _alts(
                'checking',
                'looking into',
                'investigating',
                'working on',
                'running',
                'analyzing',
                'analysing',
                'reviewing',
                'digging into',
                'scanning',
            )
            + r')\b[^.!?]{0,90}?'
            + _words('let you know', 'update you', 'report back', 'get back', 'tell you', 'share')
        ),
    ),
    (
        'give_me_a_moment',
        re.compile(
            _alts(
                r'\b(give me|just)\s+(a|one)\s+(moment|minute|min|sec|second|bit)\b',
                r'\bhang on\b',
                r'\bbear with me\b',
                r'\bone moment\b',
            )
        ),
    ),
    (
        'once_done',
        re.compile(
            r'\b(once|when|after)\s+(i|we)\s+(?:have\s+)?('
            + _alts('finish', 'finished', 'done', 'complete', 'completed', 'get', 'got')
            + r')\b[^.!?]{0,50}?\b'
            + _WE_WILL
            + r'\b'
        ),
    ),
    # Covers "rendering in the background, once it's done I'll add the audio and send it".
    (
        'once_it_is_done',
        re.compile(
            r"\b(once|when|after)\s+(it|that|this|the \w+)\s*(?:'s|is|has)?\s*("
            + _alts('done', 'finished', 'ready', 'rendered', 'complete', 'completed')
            + r')\b[^.!?]{0,60}?\b'
            + _WE_WILL
            + r'\b'
        ),
    ),
    (
        'will_wait_then',
        re.compile(
            r"\b(i(?:'| wi)?ll|i will)\s+(wait|monitor|watch|keep an eye)\b"
            r'[^.!?]{0,60}?\b(then|and)\b[^.!?]{0,30}?'
            r'\b(' + _alts('summar', 'report', 'update', 'tell you', 'let you know') + ')'
        ),
    ),
)

# Read by memory_receipt.detect_claim: the answer CLAIMS it remembered, forgot or revoked a fact.
MEMORY_CLAIM = (
    (
        'will_remember',
        re.compile(
            r"\b(i(?:'| wi)?ll|i will|i(?:'ve| have)?)\s+(always\s+)?"
            r'(remember|remembered|noted|saved|stored)\b[^.!?\n]{0,40}?'
            + _words(
                'that', 'this', 'it', 'your', 'from now on', 'going forward', 'in (my )?memory'
            )
        ),
    ),
    (
        'forgot',
        re.compile(
            r"\b(i(?:'ve| have)?|i just)\s+("
            + _alts('forgotten', 'forgot', 'removed', 'deleted', 'revoked', 'erased')
            + r')\b[^.!?\n]{0,60}?'
            + _words('memory', 'memories', 'lesson', 'note', 'that', 'it')
        ),
    ),
    (
        'saved_to_memory',
        re.compile(
            _words('saved', 'stored', 'added', 'updated', 'written')
            + r'[^.!?\n]{0,30}?\b(to|in|into)\s+(my |your |the )?(memory|memories)\b'
        ),
    ),
)

REMEMBER = re.compile(
    '('
    + _alts(
        'remember this',
        'remember that',
        'keep in mind',
        'note that',
        'make a note',
        'save this',
        'store this',
        "don't forget",
        'do not forget',
        'for future reference',
        'remember i',
    )
    + ')',
    re.I,
)

DENSE = re.compile(
    '('
    + _alts(
        'what is',
        'what are',
        'how does .{0,20}work',
        'framework',
        'methodology',
        'principle',
        'process for',
        'steps to',
        'concept of',
        'definition of',
        'model for',
        'approach to',
    )
    + ')',
    re.I,
)

STUCK = (
    "i don't have that information",
    'i do not have that information',
    'no information about',
    "i'm not sure about that",
    'i am not sure about that',
    'let me transfer you',
    'transfer you to',
    'contact our team',
    'reach out to our team',
    'a human will',
    'our staff will',
    "i can't answer that",
    'i cannot answer that',
)
