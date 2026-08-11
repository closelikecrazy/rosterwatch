import csv, io, json, os, re, secrets, sqlite3, smtplib, ssl, logging
from datetime import date, datetime, timedelta
from pathlib import Path
from email.message import EmailMessage
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
import requests, stripe
from flask import Flask, flash, redirect, render_template_string, request, url_for

APP='RosterWatch'
DB=os.getenv('DB_PATH','rosterwatch.db')
NPPES='https://npiregistry.cms.hhs.gov/api/'
CMS_CATALOG_URL=os.getenv('CMS_CATALOG_URL','https://data.cms.gov/data.json')
CMS_DATASET_TITLE='Revalidation Due Date List'
CMS_BOOTSTRAP_DATASET_ID=os.getenv('CMS_REVALIDATION_DATASET_ID','').strip()
SOURCE_STATE_PATH=Path(os.getenv('SOURCE_STATE_PATH','rosterwatch_source_state.json'))
OIG_LEIE_PAGE=os.getenv('OIG_LEIE_PAGE','https://oig.hhs.gov/exclusions/leie-database-supplement-downloads/')
LEIE_CACHE_PATH=Path(os.getenv('LEIE_CACHE_PATH','leie_updated.csv'))
OIG_VERIFY_URL='https://exclusions.oig.hhs.gov/'
log=logging.getLogger('rosterwatch.sources')
stripe.api_key=os.getenv('STRIPE_SECRET_KEY','')
PRICE_ID=os.getenv('STRIPE_PRICE_ID','')
WEBHOOK_SECRET=os.getenv('STRIPE_WEBHOOK_SECRET','')
JOB_SECRET=os.getenv('MONTHLY_JOB_SECRET','')
app=Flask(__name__); app.secret_key=os.getenv('FLASK_SECRET_KEY','dev-change-me')

CSS='''<style>body{font-family:system-ui;max-width:980px;margin:40px auto;padding:0 18px;color:#111}h1{font-size:2rem}.card{border:1px solid #ddd;border-radius:12px;padding:18px;margin:14px 0}.muted,small{color:#666}input,textarea,button{font:inherit;padding:10px}textarea,input{width:100%;box-sizing:border-box}textarea{min-height:240px}button,.btn{background:#111;color:#fff;border:0;border-radius:8px;padding:11px 16px;cursor:pointer}table{width:100%;border-collapse:collapse}th,td{text-align:left;border-bottom:1px solid #ddd;padding:9px}.price{font-size:2rem;font-weight:700}.err{background:#fee;padding:10px;border-radius:8px}.ok{background:#efe;padding:10px;border-radius:8px}</style>'''

def page(body, **ctx):
    return render_template_string('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'+CSS+'{% with m=get_flashed_messages() %}{% for x in m %}<div class="err">{{x}}</div>{% endfor %}{% endwith %}'+body, **ctx)

def conn():
    c=sqlite3.connect(DB); c.row_factory=sqlite3.Row; return c

def init():
    c=conn(); c.executescript('''
    CREATE TABLE IF NOT EXISTS practices(id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, email TEXT NOT NULL, practice_name TEXT, stripe_customer_id TEXT, stripe_subscription_id TEXT, subscription_status TEXT DEFAULT 'preview', created_at TEXT NOT NULL, last_monitored_at TEXT, last_leie_screened_at TEXT);
    CREATE TABLE IF NOT EXISTS roster(id INTEGER PRIMARY KEY, practice_id INTEGER NOT NULL, source_row INTEGER, first_name TEXT, last_name TEXT, organization_name TEXT, state TEXT, supplied_npi TEXT, resolved_npi TEXT, match_status TEXT DEFAULT 'pending', candidates_json TEXT, FOREIGN KEY(practice_id) REFERENCES practices(id));
    CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY, practice_id INTEGER NOT NULL, roster_id INTEGER NOT NULL, npi TEXT NOT NULL, enrollment_id TEXT, provider_name TEXT, enrollment_state TEXT, enrollment_type TEXT, provider_type_text TEXT, specialty TEXT, revalidation_due_date TEXT, adjusted_due_date TEXT, effective_due_date TEXT, source_dataset_id TEXT NOT NULL, source_checked_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS exclusion_screens(id INTEGER PRIMARY KEY, practice_id INTEGER NOT NULL, roster_id INTEGER NOT NULL, npi TEXT, screen_status TEXT NOT NULL, match_basis TEXT, matched_name TEXT, matched_state TEXT, exclusion_type TEXT, exclusion_date TEXT, source_checked_at TEXT NOT NULL, source_file_mtime TEXT, source_verify_url TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS ix_roster_practice ON roster(practice_id); CREATE INDEX IF NOT EXISTS ix_snap_practice ON snapshots(practice_id); CREATE INDEX IF NOT EXISTS ix_excl_practice ON exclusion_screens(practice_id);
    ''')
    cols={r[1] for r in c.execute('PRAGMA table_info(practices)').fetchall()}
    if 'last_leie_screened_at' not in cols:
        c.execute('ALTER TABLE practices ADD COLUMN last_leie_screened_at TEXT')
    c.commit(); c.close()

@app.before_request
def _db(): init()

def norm(s): return re.sub(r'[^a-z0-9]','',(s or '').lower())

def valid_npi(n):
    n=re.sub(r'\D','',n or '')
    if len(n)!=10:return False
    digits=[int(x) for x in '80840'+n[:9]]; total=0; parity=1
    for i,d in enumerate(digits):
        if i%2==parity:
            d*=2
            if d>9:d-=9
        total+=d
    return (10-total%10)%10==int(n[-1])

def parse_roster(text):
    text=(text or '').strip(); out=[]; errs=[]
    if not text:return [],['Roster is empty.']
    first=text.splitlines()[0].lower()
    if ',' in first and any(k in first for k in ('npi','first_name','last_name','organization_name')):
        for i,r in enumerate(csv.DictReader(io.StringIO(text)),2):
            out.append({'row':i,'npi':re.sub(r'\D','',r.get('npi') or ''),'first':(r.get('first_name') or '').strip(),'last':(r.get('last_name') or '').strip(),'org':(r.get('organization_name') or '').strip(),'state':(r.get('state') or r.get('state_code') or '').strip().upper()})
    else:
        for i,line in enumerate(text.splitlines(),1):
            if not line.strip():continue
            p=[x.strip() for x in line.split('|')]; names=p[0].split(); out.append({'row':i,'npi':re.sub(r'\D','',p[2]) if len(p)>2 else '','first':names[0] if len(names)>1 else '','last':' '.join(names[1:]) if len(names)>1 else '','org':'','state':p[1].upper() if len(p)>1 else ''})
    for r in out:
        if r['npi'] and not valid_npi(r['npi']): errs.append(f"Row {r['row']}: invalid NPI.")
        if not r['npi'] and not ((r['first'] and r['last'] and r['state']) or (r['org'] and r['state'])): errs.append(f"Row {r['row']}: provide NPI or exact name + state.")
    return out,errs

def nppes(row):
    p={'version':'2.1','limit':20}
    if row['supplied_npi']:p['number']=row['supplied_npi']
    elif row['organization_name']:p.update({'organization_name':row['organization_name'],'state':row['state']})
    else:p.update({'enumeration_type':'NPI-1','first_name':row['first_name'],'last_name':row['last_name'],'state':row['state']})
    r=requests.get(NPPES,params=p,timeout=20);r.raise_for_status();return r.json().get('results',[])

def cand(x):
    b=x.get('basic',{}); ads=x.get('addresses',[]); a=next((z for z in ads if z.get('address_purpose')=='LOCATION'),ads[0] if ads else {})
    return {'npi':str(x.get('number','')),'status':b.get('status'),'first':b.get('first_name',''),'last':b.get('last_name',''),'org':b.get('organization_name',''),'city':a.get('city',''),'state':a.get('state',''),'taxonomy':next((t.get('desc','') for t in x.get('taxonomies',[]) if t.get('primary')),'')}

def resolve_row(row):
    xs=[cand(x) for x in nppes(row)]
    if row['supplied_npi']:
        ex=[x for x in xs if x['npi']==row['supplied_npi']]
        return ('resolved',ex[0],ex) if len(ex)==1 and ex[0]['status']=='A' else ('ambiguous',None,ex)
    if row['organization_name']:
        ex=[x for x in xs if norm(x['org'])==norm(row['organization_name']) and x['state'].upper()==row['state'].upper() and x['status']=='A']
    else:
        ex=[x for x in xs if norm(x['first'])==norm(row['first_name']) and norm(x['last'])==norm(row['last_name']) and x['state'].upper()==row['state'].upper() and x['status']=='A']
    return ('resolved',ex[0],xs) if len(ex)==1 else ('ambiguous' if len(ex)>1 else 'unresolved',None,ex or xs[:10])

def f(row,*names):
    for n in names:
        if row.get(n) not in (None,''):return str(row[n]).strip()
    return ''

def due(row): return f(row,'Adjusted Due Date','ADJSTD_DUE_DT','Adjusted_Due_Date') or f(row,'Revalidation Due Date','REVAL_DUE_DT','Revalidation_Due_Date') or 'TBD'

def due_status(x):
    if not x or x.upper() in ('TBD','NO_MATCH'):return 'MONITORED'
    d=None
    for fmt in ('%Y-%m-%d','%m/%d/%Y','%Y%m%d'):
        try:d=datetime.strptime(x,fmt).date();break
        except ValueError:pass
    if not d:return 'DATE_REVIEW'
    n=(d-date.today()).days
    if n<0:return 'PAST_DUE_DATE'
    if n<=30:return 'DUE_30'
    if n<=60:return 'DUE_60'
    if n<=90:return 'DUE_90'
    if n<=180:return 'DUE_180'
    return 'FUTURE'

def checked_date(ts):
    if not ts:
        return 'today'
    return str(ts)[:10]

def customer_due_label(row):
    value=(row['effective_due_date'] or '').strip() if row['effective_due_date'] is not None else ''
    if not value or value.upper() in ('TBD','NO_MATCH'):
        return f"Monitored · No date published yet — checked {checked_date(row['source_checked_at'])}"
    return value

def _load_source_state():
    if not SOURCE_STATE_PATH.exists():
        return {}
    try:
        data=json.loads(SOURCE_STATE_PATH.read_text(encoding='utf-8'))
        return data if isinstance(data,dict) else {}
    except Exception as ex:
        log.warning('source state read failed: %s',ex)
        return {}


def _save_source_state(state):
    SOURCE_STATE_PATH.parent.mkdir(parents=True,exist_ok=True)
    tmp=SOURCE_STATE_PATH.with_suffix(SOURCE_STATE_PATH.suffix+'.tmp')
    tmp.write_text(json.dumps(state,indent=2,sort_keys=True),encoding='utf-8')
    tmp.replace(SOURCE_STATE_PATH)


def _parse_iso_date(value):
    if not value:return None
    text=str(value).strip()
    for fmt in ('%Y-%m-%d','%Y-%m','%m-%Y'):
        try:return datetime.strptime(text[:10] if fmt=='%Y-%m-%d' else text[:7],fmt).date()
        except (ValueError,TypeError):pass
    return None


def _cms_distribution_release(distribution):
    title=str(distribution.get('title') or '')
    m=re.search(r':\s*(\d{4}-\d{2}-\d{2})\s*$',title)
    if m:return m.group(1)
    temporal=str(distribution.get('temporal') or '')
    if re.match(r'^\d{4}-\d{2}-\d{2}',temporal):return temporal[:10]
    modified=str(distribution.get('modified') or '')
    return modified[:10] if re.match(r'^\d{4}-\d{2}-\d{2}',modified) else ''


def _dataset_id_from_api_url(url):
    m=re.search(r'/dataset/([0-9a-fA-F-]{36})/data(?:$|[/?#])',str(url or ''))
    return m.group(1).lower() if m else ''


def resolve_cms_latest(force=False):
    """Resolve the latest CMS Revalidation Due Date List API distribution.

    The public Open Data Catalog (data.json) is authoritative. The last successful
    dataset ID is persisted locally. CMS_REVALIDATION_DATASET_ID is accepted only
    as a deployment/bootstrap seed, never as a hard-coded code fallback.
    """
    state=_load_source_state(); cached=state.get('cms') or {}
    checked=_parse_iso_date(cached.get('catalog_checked_at'))
    if not force and cached.get('dataset_id') and checked and (date.today()-checked).days < 1:
        return cached
    try:
        r=requests.get(CMS_CATALOG_URL,timeout=30);r.raise_for_status();catalog=r.json()
        datasets=catalog.get('dataset') or []
        matches=[d for d in datasets if str(d.get('title') or '').strip()==CMS_DATASET_TITLE]
        if not matches:raise RuntimeError('CMS catalog does not contain Revalidation Due Date List')
        distributions=[]
        for d in matches:
            for dist in d.get('distribution') or []:
                api=dist.get('accessURL') or ''
                dataset_id=_dataset_id_from_api_url(api)
                if str(dist.get('format') or '').upper()=='API' and dataset_id:
                    distributions.append((d,dist,dataset_id))
        if not distributions:raise RuntimeError('CMS catalog has no API distribution for Revalidation Due Date List')
        latest=[x for x in distributions if str(x[1].get('description') or '').lower()=='latest']
        pool=latest or distributions
        def sort_key(x):
            release=_cms_distribution_release(x[1])
            modified=str(x[1].get('modified') or x[0].get('modified') or '')
            return (release,modified,x[2])
        d,dist,dataset_id=max(pool,key=sort_key)
        resolved={
            'dataset_id':dataset_id,
            'api_url':dist.get('accessURL') or f'https://data.cms.gov/data-api/v1/dataset/{dataset_id}/data',
            'release_date':_cms_distribution_release(dist),
            'version_title':dist.get('title') or '',
            'catalog_checked_at':date.today().isoformat(),
            'resolved_at':datetime.utcnow().isoformat()+'Z',
            'source':'cms_catalog'
        }
        state['cms']=resolved;_save_source_state(state);return resolved
    except Exception as ex:
        log.exception('CMS latest-release resolution failed; using last-known-good when available')
        if cached.get('dataset_id'):
            return cached
        if CMS_BOOTSTRAP_DATASET_ID:
            bootstrap={
                'dataset_id':CMS_BOOTSTRAP_DATASET_ID,
                'api_url':f'https://data.cms.gov/data-api/v1/dataset/{CMS_BOOTSTRAP_DATASET_ID}/data',
                'release_date':'',
                'version_title':'bootstrap environment value',
                'catalog_checked_at':'',
                'resolved_at':datetime.utcnow().isoformat()+'Z',
                'source':'environment_bootstrap'
            }
            state['cms']=bootstrap;_save_source_state(state);return bootstrap
        raise RuntimeError('CMS latest-release resolver failed and no last-known-good dataset ID is available') from ex


def cms_lookup(npis):
    # Targeted exact-NPI lookups only. No national CMS dataset pagination.
    source=resolve_cms_latest()
    cms_url=source['api_url']
    want={str(n) for n in npis if n}
    found={n:[] for n in want}
    for npi in sorted(want):
        r=requests.get(cms_url,params={'filter[NPI]':npi,'size':100},timeout=30)
        r.raise_for_status()
        rows=r.json()
        found[npi]=[row for row in rows if str(row.get('NPI') or '').strip()==npi]
    return found,source


class _LEIEPageParser(HTMLParser):
    def __init__(self):
        super().__init__();self.links=[];self._href=None;self._text=[]
    def handle_starttag(self,tag,attrs):
        if tag.lower()=='a':
            self._href=dict(attrs).get('href');self._text=[]
    def handle_data(self,data):
        if self._href is not None:self._text.append(data)
    def handle_endtag(self,tag):
        if tag.lower()=='a' and self._href is not None:
            self.links.append((' '.join(''.join(self._text).split()),self._href));self._href=None;self._text=[]


def _release_month_tuple(label):
    text=str(label or '')
    m=re.search(r'\b(0[1-9]|1[0-2])-(20\d{2})\b',text)
    if m:return (int(m.group(2)),int(m.group(1)))
    m=re.search(r'\b(20\d{2})-(0[1-9]|1[0-2])\b',text)
    return (int(m.group(1)),int(m.group(2))) if m else None


def resolve_oig_latest():
    r=requests.get(OIG_LEIE_PAGE,timeout=30);r.raise_for_status()
    parser=_LEIEPageParser();parser.feed(r.text)
    candidates=[]
    for text,href in parser.links:
        if re.search(r'\bUpdated\s+LEIE\s+Database\b',text,re.I) and re.search(r'\.csv(?:$|[?#])',href,re.I):
            rel=_release_month_tuple(text)
            if rel:candidates.append((rel,text,urljoin(OIG_LEIE_PAGE,href)))
    if not candidates:
        raise RuntimeError('Official OIG page did not expose a labeled Updated LEIE Database CSV')
    rel,label,url=max(candidates,key=lambda x:x[0])
    return {'release_month':f'{rel[0]:04d}-{rel[1]:02d}','version_label':label,'download_url':url,'page_checked_at':datetime.utcnow().isoformat()+'Z'}


def ensure_leie_cache(force=False):
    # Resolve the newest complete LEIE from the official download page. Never downgrade.
    state=_load_source_state();stored=state.get('oig') or {}
    stale=True
    if LEIE_CACHE_PATH.exists():
        age=datetime.utcnow()-datetime.utcfromtimestamp(LEIE_CACHE_PATH.stat().st_mtime)
        stale=age > timedelta(days=28)
    if not (force or stale):
        return LEIE_CACHE_PATH
    try:
        resolved=resolve_oig_latest()
        new_rel=_release_month_tuple(resolved.get('release_month'))
        old_rel=_release_month_tuple(stored.get('release_month'))
        if old_rel and new_rel and new_rel < old_rel:
            log.error('Rejected older OIG LEIE release %s; stored release is %s',resolved.get('release_month'),stored.get('release_month'))
            if LEIE_CACHE_PATH.exists():return LEIE_CACHE_PATH
            raise RuntimeError('Newest discovered OIG LEIE release is older than stored release and no cached file exists')
        if old_rel and new_rel and new_rel == old_rel and LEIE_CACHE_PATH.exists():
            stored.update(resolved);state['oig']=stored;_save_source_state(state);return LEIE_CACHE_PATH
        dl=requests.get(resolved['download_url'],timeout=60);dl.raise_for_status()
        if not dl.content or b',' not in dl.content[:4096]:
            raise RuntimeError('OIG LEIE download did not return a CSV file')
        LEIE_CACHE_PATH.parent.mkdir(parents=True,exist_ok=True)
        tmp=LEIE_CACHE_PATH.with_suffix(LEIE_CACHE_PATH.suffix+'.tmp');tmp.write_bytes(dl.content);tmp.replace(LEIE_CACHE_PATH)
        resolved['downloaded_at']=datetime.utcnow().isoformat()+'Z'
        state['oig']=resolved;_save_source_state(state)
        return LEIE_CACHE_PATH
    except Exception as ex:
        log.exception('OIG latest-release resolution/download failed; using last-known-good when available')
        if LEIE_CACHE_PATH.exists() and stored.get('release_month'):
            return LEIE_CACHE_PATH
        raise RuntimeError('OIG latest-release resolver failed and no last-known-good LEIE file is available') from ex


def _leie_header(row,*names):
    normalized={norm(k):(v or '').strip() for k,v in row.items() if k is not None}
    for name in names:
        value=normalized.get(norm(name),'')
        if value:return value
    return ''


def leie_screen_rows(roster_rows,force_refresh=False):
    path=ensure_leie_cache(force=force_refresh)
    by_npi={}; by_name_state={}
    with path.open('r',encoding='latin-1',newline='') as fh:
        for row in csv.DictReader(fh):
            npi=re.sub(r'\D','',_leie_header(row,'NPI'))
            last=_leie_header(row,'LASTNAME','LAST NAME')
            first=_leie_header(row,'FIRSTNAME','FIRST NAME')
            business=_leie_header(row,'BUSNAME','BUSINESS NAME')
            state=_leie_header(row,'STATE').upper()
            if npi and npi!='0000000000':by_npi.setdefault(npi,[]).append(row)
            if business:by_name_state.setdefault(('org',norm(business),state),[]).append(row)
            if first and last:by_name_state.setdefault(('person',norm(first),norm(last),state),[]).append(row)
    checked=datetime.utcnow().isoformat()+'Z'
    mtime=datetime.utcfromtimestamp(path.stat().st_mtime).isoformat()+'Z'
    results=[]
    for rr in roster_rows:
        npi=re.sub(r'\D','',rr['resolved_npi'] or rr['supplied_npi'] or '')
        exact=by_npi.get(npi,[]) if npi else []
        if exact:
            x=exact[0]
            matched_name=(_leie_header(x,'BUSNAME','BUSINESS NAME') or ' '.join(filter(None,[_leie_header(x,'FIRSTNAME','FIRST NAME'),_leie_header(x,'LASTNAME','LAST NAME')]))).strip()
            results.append({'roster_id':rr['id'],'npi':npi,'status':'EXACT NPI MATCH — VERIFY AT SOURCE','basis':'EXACT_NPI','matched_name':matched_name,'state':_leie_header(x,'STATE'),'excltype':_leie_header(x,'EXCLTYPE','EXCLUSION TYPE'),'excldate':_leie_header(x,'EXCLDATE','EXCLUSION DATE'),'checked':checked,'mtime':mtime})
            continue
        if rr['organization_name']:
            possible=by_name_state.get(('org',norm(rr['organization_name']),str(rr['state'] or '').upper()),[])
        else:
            possible=by_name_state.get(('person',norm(rr['first_name']),norm(rr['last_name']),str(rr['state'] or '').upper()),[])
        if possible:
            x=possible[0]
            matched_name=(_leie_header(x,'BUSNAME','BUSINESS NAME') or ' '.join(filter(None,[_leie_header(x,'FIRSTNAME','FIRST NAME'),_leie_header(x,'LASTNAME','LAST NAME')]))).strip()
            results.append({'roster_id':rr['id'],'npi':npi,'status':'POSSIBLE MATCH — VERIFY AT SOURCE','basis':'EXACT_NAME_STATE_ONLY','matched_name':matched_name,'state':_leie_header(x,'STATE'),'excltype':_leie_header(x,'EXCLTYPE','EXCLUSION TYPE'),'excldate':_leie_header(x,'EXCLDATE','EXCLUSION DATE'),'checked':checked,'mtime':mtime})
        else:
            results.append({'roster_id':rr['id'],'npi':npi,'status':'NO LEIE MATCH FOUND','basis':'NO_MATCH','matched_name':'','state':'','excltype':'','excldate':'','checked':checked,'mtime':mtime})
    return results


def refresh_leie(pid,force_refresh=False):
    c=conn(); rs=c.execute('SELECT * FROM roster WHERE practice_id=? AND resolved_npi IS NOT NULL',(pid,)).fetchall()
    try:
        results=leie_screen_rows(rs,force_refresh=force_refresh)
    except Exception:
        now=datetime.utcnow().isoformat()+'Z'
        c.execute('DELETE FROM exclusion_screens WHERE practice_id=?',(pid,))
        for rr in rs:
            c.execute("INSERT INTO exclusion_screens(practice_id,roster_id,npi,screen_status,match_basis,source_checked_at,source_file_mtime,source_verify_url) VALUES(?,?,?,?,?,?,?,?)",(pid,rr['id'],rr['resolved_npi'],'LEIE_SOURCE_UNAVAILABLE','SOURCE_ERROR',now,'',OIG_VERIFY_URL))
        c.execute('UPDATE practices SET last_leie_screened_at=? WHERE id=?',(now,pid)); c.commit(); c.close(); return
    c.execute('DELETE FROM exclusion_screens WHERE practice_id=?',(pid,))
    for x in results:
        c.execute("INSERT INTO exclusion_screens(practice_id,roster_id,npi,screen_status,match_basis,matched_name,matched_state,exclusion_type,exclusion_date,source_checked_at,source_file_mtime,source_verify_url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(pid,x['roster_id'],x['npi'],x['status'],x['basis'],x['matched_name'],x['state'],x['excltype'],x['excldate'],x['checked'],x['mtime'],OIG_VERIFY_URL))
    last=results[0]['checked'] if results else datetime.utcnow().isoformat()+'Z'
    c.execute('UPDATE practices SET last_leie_screened_at=? WHERE id=?',(last,pid)); c.commit(); c.close()


def leie_screens(pid):
    c=conn(); rows=c.execute('SELECT * FROM exclusion_screens WHERE practice_id=? ORDER BY roster_id',(pid,)).fetchall(); c.close(); return rows

def refresh(pid):
    c=conn(); rs=c.execute('SELECT * FROM roster WHERE practice_id=? AND resolved_npi IS NOT NULL',(pid,)).fetchall(); data,cms_source=cms_lookup([r['resolved_npi'] for r in rs]); cms_dataset=cms_source['dataset_id']; now=datetime.utcnow().isoformat()+'Z'; c.execute('DELETE FROM snapshots WHERE practice_id=?',(pid,))
    for rr in rs:
        rows=data.get(rr['resolved_npi'],[])
        if not rows:
            c.execute('INSERT INTO snapshots(practice_id,roster_id,npi,provider_name,effective_due_date,source_dataset_id,source_checked_at) VALUES(?,?,?,?,?,?,?)',(pid,rr['id'],rr['resolved_npi'],' '.join(filter(None,[rr['first_name'],rr['last_name']])) or rr['organization_name'],'NO_MATCH',cms_dataset,now));continue
        for r in rows:
            name=' '.join(filter(None,[f(r,'First Name','FIRST_NAME','First_Name'),f(r,'Last Name','LAST_NAME','Last_Name')])) or f(r,'Organization Name','ORG_NAME','Organization_Name')
            c.execute('''INSERT INTO snapshots(practice_id,roster_id,npi,enrollment_id,provider_name,enrollment_state,enrollment_type,provider_type_text,specialty,revalidation_due_date,adjusted_due_date,effective_due_date,source_dataset_id,source_checked_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(pid,rr['id'],rr['resolved_npi'],f(r,'Enrollment ID','ENRLMT_ID','Enrollment_Id'),name,f(r,'Enrollment State Code','ENRLMT_STATE_CD','State_Abbreviation'),f(r,'Enrollment Type','ENRLMT_TYPE','Enrollment_Type'),f(r,'Provider Type Text','PROVIDER_TYPE_DESC','Provider_Type_Text'),f(r,'Enrollment Specialty','ENRLMT_SPECIALTY','Enrollment_Specialty'),f(r,'Revalidation Due Date','REVAL_DUE_DT','Revalidation_Due_Date'),f(r,'Adjusted Due Date','ADJSTD_DUE_DT','Adjusted_Due_Date'),due(r),cms_dataset,now))
    c.execute('UPDATE practices SET last_monitored_at=? WHERE id=?',(now,pid));c.commit();c.close()

def practice(token):
    c=conn();p=c.execute('SELECT * FROM practices WHERE token=?',(token,)).fetchone();c.close();return p

def snaps(pid):
    c=conn();x=c.execute('SELECT * FROM snapshots WHERE practice_id=? ORDER BY provider_name,enrollment_id',(pid,)).fetchall();c.close();return x

@app.route('/',methods=['GET','POST'])
def home():
    if request.method=='POST':
        email=request.form.get('email','').strip().lower(); pname=request.form.get('practice_name','').strip(); text=request.form.get('roster',''); rows,errs=parse_roster(text)
        if '@' not in email:errs.append('Valid practice email required.')
        if errs:
            for e in errs:flash(e)
        else:
            c=conn();token=secrets.token_urlsafe(24);cur=c.execute('INSERT INTO practices(token,email,practice_name,created_at) VALUES(?,?,?,?)',(token,email,pname,datetime.utcnow().isoformat()+'Z'));pid=cur.lastrowid
            for r in rows:c.execute('INSERT INTO roster(practice_id,source_row,first_name,last_name,organization_name,state,supplied_npi) VALUES(?,?,?,?,?,?,?)',(pid,r['row'],r['first'],r['last'],r['org'],r['state'],r['npi']))
            c.commit();c.close();return redirect(url_for('match',token=token))
    return page('''<p class="muted"><strong>RosterWatch</strong> · Medicare enrollment and exclusion monitoring for medical groups</p><h1>Every provider deadline in one place that doesn't depend on anyone remembering.</h1><p>RosterWatch checks your provider roster against Medicare enrollment records and federal exclusion information, then keeps monitoring it.</p><p><strong>Scan your roster — free</strong><br><small>Results in about a minute. No account, no card, no call.</small></p><div class="card"><form method="post"><label>Practice name</label><input name="practice_name" placeholder="Example Medical Group"><label>Where should we send monitoring reports?</label><input type="email" name="email" placeholder="credentialing@example.com" required><label>Provider roster</label><textarea name="roster" placeholder="npi,first_name,last_name,state\n1234567890,Jane,Smith,NV\n\nor\nJane Smith | NV | 1234567890" required></textarea><p><small>Provider business information only. Do not enter patient information or PHI.</small></p><button>Scan your roster — free</button></form></div><p class="muted"><small>RosterWatch monitors public Medicare enrollment and federal OIG exclusion information. It does not file credentials, submit revalidations, or guarantee compliance.</small></p>''')

@app.route('/match/<token>')
def match(token):
    p=practice(token)
    if not p:return 'Not found',404
    c=conn(); rows=c.execute('SELECT * FROM roster WHERE practice_id=?',(p['id'],)).fetchall()
    for rr in rows:
        try:status,sel,cands=resolve_row(dict(rr))
        except Exception:status,sel,cands='source_error',None,[]
        c.execute('UPDATE roster SET match_status=?,candidates_json=?,resolved_npi=? WHERE id=?',(status,json.dumps(cands),sel['npi'] if sel else None,rr['id']))
    c.commit();c.close();return redirect(url_for('resolve',token=token))

@app.route('/resolve/<token>',methods=['GET','POST'])
def resolve(token):
    p=practice(token)
    if not p:return 'Not found',404
    c=conn()
    if request.method=='POST':
        rid=int(request.form['row_id']);npi=re.sub(r'\D','',request.form.get('npi',''))
        if valid_npi(npi):c.execute("UPDATE roster SET resolved_npi=?,match_status='customer_confirmed' WHERE id=? AND practice_id=?",(npi,rid,p['id']));c.commit()
        else:flash('Enter a valid 10-digit NPI.')
    unresolved=c.execute('SELECT * FROM roster WHERE practice_id=? AND resolved_npi IS NULL',(p['id'],)).fetchall();resolved=c.execute('SELECT * FROM roster WHERE practice_id=? AND resolved_npi IS NOT NULL',(p['id'],)).fetchall();c.close()
    if not unresolved and resolved:return redirect(url_for('results',token=token))
    html='<p class="muted"><strong>RosterWatch</strong></p><h1>Confirm the right provider</h1><p>We found more than one possible public NPI identity. Choose the correct provider below. RosterWatch will not guess.</p>'
    for r in unresolved:
        cs=json.loads(r['candidates_json'] or '[]');html+='<div class="card"><b>'+((r['first_name']+' '+r['last_name']).strip() or r['organization_name'])+'</b>'
        for x in cs:html+=f'''<form method="post"><input type="hidden" name="row_id" value="{r['id']}"><input type="hidden" name="npi" value="{x['npi']}"><button>{x['first']} {x['last']} {x['org']} — NPI {x['npi']} — {x['city']}, {x['state']} — {x['taxonomy']}</button></form>'''
        html+=f'''<form method="post"><input type="hidden" name="row_id" value="{r['id']}"><label>Or enter the provider's exact NPI</label><input name="npi" maxlength="10"><button>Confirm this NPI</button></form></div>'''
    return page(html)

@app.route('/results/<token>')
def results(token):
    p=practice(token)
    if not p:return 'Not found',404
    if not snaps(p['id']):
        try:refresh(p['id'])
        except Exception:flash('CMS public source is temporarily unavailable. Please retry.')
    if not leie_screens(p['id']):
        refresh_leie(p['id'])
    rows=snaps(p['id']);body='<p class="muted"><strong>RosterWatch</strong> · Free roster scan</p><h1>Your roster scan is ready</h1><p>Here is the current public Medicare enrollment and revalidation information for the providers you confirmed.</p><p class="muted">When CMS has not published a date yet, RosterWatch keeps that provider monitored instead of treating the record as missing.</p><table><tr><th>Provider</th><th>NPI</th><th>Enrollment</th><th>State</th><th>Specialty</th><th>Revalidation</th><th>Status</th></tr>'
    for r in rows:body+=f"<tr><td>{r['provider_name']}</td><td>{r['npi']}</td><td>{r['enrollment_id'] or '—'}</td><td>{r['enrollment_state'] or '—'}</td><td>{r['specialty'] or '—'}</td><td><b>{customer_due_label(r)}</b></td><td>{due_status(r['effective_due_date'])}</td></tr>"
    body+='</table><h2>Federal exclusion screen</h2><p class="muted">RosterWatch compares confirmed providers with the current federal OIG LEIE data. A possible identity match is not treated as a confirmed exclusion. <strong>POSSIBLE MATCH — VERIFY AT SOURCE</strong> means the practice must verify the identity at the official OIG source.</p><table><tr><th>NPI</th><th>Result</th><th>Match basis</th><th>Matched name</th></tr>'
    for x in leie_screens(p['id']):body+=f"<tr><td>{x['npi'] or '—'}</td><td><b>{x['screen_status']}</b></td><td>{x['match_basis']}</td><td>{x['matched_name'] or '—'}</td></tr>"
    body+=f'''</table><div class="card"><h2>Keep this roster monitored</h2><div class="price">$99/month</div><p>RosterWatch rechecks public Medicare enrollment/revalidation records and the federal OIG LEIE, then sends a monthly monitoring report.</p><form method="post" action="{url_for('checkout',token=token)}"><button>Start monitoring — $99/month</button></form><p><small>No patient information. No credential filing. No revalidation submission. No sales call. RosterWatch is a monitoring service and does not guarantee compliance. Possible exclusion matches must be verified at the official source.</small></p></div>''';return page(body)

@app.route('/checkout/<token>',methods=['POST'])
def checkout(token):
    p=practice(token)
    if not p:return 'Not found',404
    if not stripe.api_key or not PRICE_ID:return 'Stripe not configured',503
    s=stripe.checkout.Session.create(mode='subscription',customer_email=p['email'],line_items=[{'price':PRICE_ID,'quantity':1}],success_url=url_for('success',token=token,_external=True)+'?session_id={CHECKOUT_SESSION_ID}',cancel_url=url_for('results',token=token,_external=True),metadata={'practice_id':str(p['id'])},subscription_data={'metadata':{'practice_id':str(p['id'])}})
    return redirect(s.url,303)

@app.route('/success/<token>')
def success(token):
    p=practice(token)
    if not p:return 'Not found',404
    return page(f'''<p class="muted"><strong>RosterWatch</strong></p><h1>Monitoring activated</h1><div class="card"><p>Your roster is now enrolled in monthly Medicare enrollment/revalidation and federal OIG exclusion monitoring.</p><p>Monthly reports will go to <b>{p['email']}</b>.</p><a class="btn" href="{url_for('account',token=token)}">View monitoring</a></div><p class="muted"><small>RosterWatch does not file credentials or submit Medicare revalidations. Possible exclusion matches must be verified at the official source.</small></p>''')

@app.route('/account/<token>')
def account(token):
    p=practice(token)
    if not p:return 'Not found',404
    body=f"<p class='muted'><strong>RosterWatch</strong> · Medicare enrollment and exclusion monitoring</p><h1>{p['practice_name'] or 'Practice'} monitoring</h1><p>Subscription: <b>{p['subscription_status']}</b> · Medicare checked: {checked_date(p['last_monitored_at'])} · Federal exclusion screen: {checked_date(p['last_leie_screened_at'])}</p><table><tr><th>Provider</th><th>NPI</th><th>Enrollment</th><th>Revalidation</th><th>Status</th></tr>"
    for r in snaps(p['id']):body+=f"<tr><td>{r['provider_name']}</td><td>{r['npi']}</td><td>{r['enrollment_id'] or '—'}</td><td>{customer_due_label(r)}</td><td>{due_status(r['effective_due_date'])}</td></tr>"
    body+='</table><h2>Federal exclusion screen</h2><p class="muted">Possible identity matches are not confirmed exclusions and must be verified at the official OIG source.</p><table><tr><th>NPI</th><th>Result</th><th>Matched name</th></tr>'
    for x in leie_screens(p['id']):body+=f"<tr><td>{x['npi'] or '—'}</td><td>{x['screen_status']}</td><td>{x['matched_name'] or '—'}</td></tr>"
    body+='</table>'
    if p['stripe_customer_id']:body+=f'''<form method="post" action="{url_for('billing',token=token)}"><button>Manage billing / cancel</button></form>'''
    return page(body)

@app.route('/billing/<token>',methods=['POST'])
def billing(token):
    p=practice(token)
    if not p or not p['stripe_customer_id']:return 'Billing portal unavailable',400
    s=stripe.billing_portal.Session.create(customer=p['stripe_customer_id'],return_url=url_for('account',token=token,_external=True));return redirect(s.url,303)

@app.route('/stripe/webhook',methods=['POST'])
def stripe_webhook():
    try:e=stripe.Webhook.construct_event(request.data,request.headers.get('Stripe-Signature',''),WEBHOOK_SECRET)
    except Exception:return 'invalid',400
    o=e['data']['object'];c=conn()
    if e['type']=='checkout.session.completed':
        pid=int(o['metadata']['practice_id']);c.execute("UPDATE practices SET stripe_customer_id=?,stripe_subscription_id=?,subscription_status='active' WHERE id=?",(o.get('customer'),o.get('subscription'),pid))
    elif e['type'] in ('customer.subscription.updated','customer.subscription.deleted'):
        pid=o.get('metadata',{}).get('practice_id')
        if pid:c.execute('UPDATE practices SET subscription_status=? WHERE id=?',(o.get('status','unknown'),int(pid)))
    c.commit();c.close();return 'ok'

def send_mail(to,subject,body):
    host=os.getenv('SMTP_HOST');user=os.getenv('SMTP_USER');pw=os.getenv('SMTP_PASSWORD');port=int(os.getenv('SMTP_PORT','587'))
    if not(host and user and pw):return False
    m=EmailMessage();m['From']=os.getenv('SMTP_FROM',user);m['To']=to;m['Subject']=subject;m.set_content(body)
    with smtplib.SMTP(host,port) as s:s.starttls(context=ssl.create_default_context());s.login(user,pw);s.send_message(m)
    return True

@app.route('/jobs/monthly-monitor',methods=['POST'])
def monthly():
    if not JOB_SECRET or request.headers.get('X-Job-Secret')!=JOB_SECRET:return 'forbidden',403
    c=conn();ps=c.execute("SELECT * FROM practices WHERE subscription_status IN ('active','trialing')").fetchall();c.close();out=[]
    # Refresh official source pointers once for the monthly batch, then reuse last-known-good state.
    try: resolve_cms_latest(force=True)
    except Exception: pass
    try: ensure_leie_cache(force=True)
    except Exception: pass
    for p in ps:
        try:
            refresh(p['id']);refresh_leie(p['id'],force_refresh=False);fresh=practice(p['token']);lines=[f'{APP} — Monthly Medicare Enrollment and Exclusion Monitoring',f"Practice: {fresh['practice_name'] or fresh['email']}",f"CMS source checked: {fresh['last_monitored_at']}",f"OIG LEIE screen run: {fresh['last_leie_screened_at']}",'','Public-source monitoring only. No credential filing or revalidation submission. RosterWatch does not guarantee compliance. Possible exclusion matches must be verified at the official OIG source.','']
            for r in snaps(p['id']):lines.append(f"CMS | {r['provider_name']} | NPI {r['npi']} | Enrollment {r['enrollment_id'] or '—'} | Revalidation {customer_due_label(r)} | {due_status(r['effective_due_date'])}")
            lines+=['','OIG LEIE SCREEN']
            for x in leie_screens(p['id']):lines.append(f"OIG | NPI {x['npi'] or '—'} | {x['screen_status']} | Basis {x['match_basis']} | Match {x['matched_name'] or '—'} | Screened {x['source_checked_at']}")
            out.append({'practice_id':p['id'],'sent':send_mail(p['email'],f'{APP} monthly report','\n'.join(lines))})
        except Exception as ex:out.append({'practice_id':p['id'],'error':str(ex)[:160]})
    return {'processed':out}

if __name__=='__main__':init();app.run(host='0.0.0.0',port=int(os.getenv('PORT','8000')),debug=os.getenv('FLASK_DEBUG')=='1')
