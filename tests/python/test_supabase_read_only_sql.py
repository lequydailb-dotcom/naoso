"""Read only lets a plain SELECT through, but only on Supabase's own MCP server pinned to read_only=true.

    python tests/run.py supabase_read_only_sql      (no network)

Covered:
  1. the lock: only https://mcp.supabase.com carrying read_only=true plus a project_ref qualifies;
     any other host, a URL missing the flag, or read_only=false leaves things as they were;
  2. `is_read_only_sql` accepts a single plain read and rejects writes, stacked statements, CTEs
     that modify data, SELECT INTO, row locks, EXPLAIN ANALYZE, functions with side effects and
     quoting left open; keywords inside string literals, quoted names or comments are ignored;
  3. classify / allowed: on the pinned server execute_sql is listed as a read, a SELECT passes and
     a write does not; on every other connection execute_sql remains a write;
  4. mcp_hub applies the rule both when it lists tools and when it calls one.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from mcp_catalog import (  # noqa: E402
    allowed,
    classify,
    is_read_only_sql,
    supabase_read_only,
    with_server_read_only,
)

broken = []


def check(label, passed, why=''):
    note = f'  [{why}]' if why and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        broken.append(label)


LOCKED = 'https://mcp.supabase.com/mcp?project_ref=abcd&read_only=true&features=database'

# 1. Which URLs count as the locked server.
check('locked Supabase URL counts', supabase_read_only(LOCKED))
NOT_LOCKED = [
    ('https://mcp.supabase.com/mcp?project_ref=abcd', 'flag missing'),
    ('https://mcp.supabase.com/mcp?project_ref=abcd&read_only=false', 'flag off'),
    ('https://mcp.supabase.com/mcp?read_only=true', 'no project'),
    ('https://mcp.supabase.com/mcp?project_ref=&read_only=true', 'empty project'),
    ('http://mcp.supabase.com/mcp?project_ref=abcd&read_only=true', 'not https'),
    (
        'https://evil.example/mcp?project_ref=abcd&read_only=true&host=mcp.supabase.com',
        'host in query',
    ),
    (
        'https://mcp.supabase.com.evil.example/mcp?project_ref=abcd&read_only=true',
        'look-alike host',
    ),
    (
        'https://mcp.supabase.com/mcp?project_ref=abcd&read_only=true&read_only=false',
        'flag repeated',
    ),
    ('', 'empty'),
    (None, 'nothing'),
]
for url, _reason in NOT_LOCKED:
    check(f'not locked: {url}', not supabase_read_only(url))

# 2. The SQL parser. Each case carries a short note on what it exercises.
READS = [
    ('select * from orders limit 10', 'plain'),
    ('SELECT count(*) FROM orders;', 'upper case, one trailing semicolon'),
    ('  select 1 ;; ', 'padding and empty statements'),
    ('with t as (select id from orders) select * from t', 'read-only CTE'),
    ('explain select * from orders', 'plain explain'),
    ("select 'delete from x' as note", 'keyword in a string'),
    ('select "update" from t', 'keyword as a quoted name'),
    ('select id -- insert here\nfrom t', 'keyword in a line comment'),
    ('select /* drop table */ 1', 'keyword in a block comment'),
    ('select $$; drop table x$$', 'dollar-quoted text'),
    ('select comment from posts', 'column named like a keyword'),
    ('select last_update, updated_at from t', 'keyword as part of a name'),
    ('(select 1) union (select 2)', 'parenthesised union'),
    ('values (1), (2)', 'bare values'),
]
for sql, _note in READS:
    check(f'read: {sql!r}', is_read_only_sql(sql))

WRITES = [
    ('insert into t values (1)', 'insert'),
    ('update t set a = 1', 'update'),
    ('delete from t', 'delete'),
    ('drop table t', 'ddl'),
    ('select 1; delete from t', 'hidden second statement'),
    ('select 1; select 2', 'two statements'),
    ('with d as (delete from t returning *) select * from d', 'modifying CTE'),
    ('select * into newt from t', 'select into'),
    ('select * from t for update', 'row lock'),
    ('select * from t for no key update', 'row lock'),
    ('select * from t for share', 'row lock'),
    ('explain analyze select * from t', 'analyze runs the query'),
    ('select pg_terminate_backend(123)', 'acting function'),
    ("select set_config('a','b',false)", 'acting function'),
    ('select pg_sleep(10)', 'acting function'),
    ("select nextval('s')", 'acting function'),
    ("select dblink_exec('x','y')", 'acting function'),
    ("select lo_import('/etc/passwd')", 'file access'),
    ("select pg_read_file('/etc/passwd')", 'file access'),
    ('copy t to stdout', 'copy'),
    ('truncate t', 'truncate'),
    ('create table x (a int)', 'ddl'),
    ("select 'unterminated", 'open string'),
    ('select 1 /* open', 'open comment'),
    ('select $a$ open', 'open dollar quote'),
    ('grant all on t to public', 'privileges'),
    ('vacuum', 'maintenance'),
    ('call proc()', 'procedure'),
    ('do $$ begin end $$', 'anonymous block'),
    ('', 'empty'),
    (None, 'nothing'),
    ('select ' + 'x,' * 12000 + '1', 'too long to parse'),
]
for sql, _note in WRITES:
    check(f'not a read: {str(sql)[:60]!r}', not is_read_only_sql(sql))

# 3. How a tool is classed and whether Read only lets it run.
pinned = with_server_read_only(None, {'url': LOCKED})
other = with_server_read_only(None, {'url': 'https://example.com/mcp'})
check('other connections are unchanged', other is None)
check(
    'listing: execute_sql is a read on the locked server',
    classify(pinned, 'execute_sql', None) == 'read',
)
check('listing: still a write elsewhere', classify(other, 'execute_sql', None) == 'write')
for label, args, expected in (
    ('call: a SELECT is a read', {'query': 'select 1'}, 'read'),
    ('call: a write stays a write', {'query': 'delete from t'}, 'write'),
    ('call: a missing query is not a read', {}, 'write'),
):
    check(label, classify(pinned, 'execute_sql', args) == expected)


def read_only_lets(meta, sql):
    return allowed(meta, 'readonly', 'full', 'execute_sql', {'query': sql})


passes, reason = read_only_lets(pinned, 'select * from orders')
check('Read only: the SELECT runs', passes, reason)
check(
    'Read only: the UPDATE is refused',
    not read_only_lets(pinned, 'update orders set paid = true')[0],
)
check('Read only elsewhere: execute_sql still refused', not read_only_lets(other, 'select 1')[0])
migration = classify(pinned, 'apply_migration', {'query': 'select 1'})
check('other Supabase tools keep their class', migration == 'write')
own_meta = {'tool_meta': {'read': ['list_*']}}
merged = with_server_read_only(own_meta, {'url': LOCKED})
check('a catalog connector keeps its own metadata', merged['tool_meta'] == {'read': ['list_*']})

# 4. mcp_hub has to call the helper on both paths.
hub_source = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
both_paths = all(
    (
        hub_source.count('mcp_catalog.with_server_read_only(') == 2,
        "(ent.get('spec') or {}).get('url')" in hub_source,
        "(raw.get('spec') or {}).get('url')" in hub_source,
    )
)
check('mcp_hub uses it when calling and when listing', both_paths)
for tool in ('apply_migration', 'reset_branch', 'rebase_branch', 'pause_project'):
    check(f"a custom connection's {tool} is not a read", classify(None, tool, {}) != 'read')

with open(__file__, encoding='utf-8') as own:
    check('no em dash in this file', chr(0x2014) not in own.read())

if broken:
    print(f'\n{len(broken)} FAIL')
    sys.exit(1)
print('\nPASS')
