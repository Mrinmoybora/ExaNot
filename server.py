"""ExaNot website server for local and Render hosting."""

import smtplib
import ssl
import getpass
import base64
import binascii
import json
import os
import re
import secrets
import threading
import webbrowser

from email.message import EmailMessage
from datetime import datetime, timezone
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import urlsplit
ROOT = Path(__file__).resolve().parent

DATA = ROOT / 'private_data'
DATA.mkdir(exist_ok=True)

FILES = DATA / 'pdfs'
FILES.mkdir(exist_ok=True)

DB = DATA / 'store.json'

# QR code image location
QR_FILE = ROOT / 'assets' / 'payment-qr.png'

LOCK = threading.RLock()
SESSIONS = set()

# Detect Render hosting
IS_RENDER = os.environ.get('RENDER') == 'true'

# Administrator password
PASSWORD = os.environ.get('EXAMPREP_ADMIN_PASSWORD')

if not PASSWORD:
    if IS_RENDER:
        raise RuntimeError('Administrator password is not configured.')
    PASSWORD = 'demo1234'

# Server configuration for local and online hosting
HOST = '0.0.0.0' if IS_RENDER else '127.0.0.1'
PORT = int(os.environ.get('PORT', '8765'))

# Email configuration
OWNER_EMAIL = os.environ.get(
    'EXANOT_OWNER_EMAIL', ''
).strip()

SMTP_EMAIL = os.environ.get(
    'EXANOT_SMTP_EMAIL', ''
).strip()

SMTP_PASSWORD = os.environ.get(
    'EXANOT_SMTP_PASSWORD', ''
).replace(' ', '')

MAIL_TESTED = False
MAIL_STATUS = 'Not tested in this session'
def mail_ready(): return bool(OWNER_EMAIL and SMTP_EMAIL and SMTP_PASSWORD)
def send_mail(owner, sender, password, subject, content):
    msg=EmailMessage(); msg['From']=sender; msg['To']=owner
    msg['Subject']=subject; msg.set_content(content)
    with smtplib.SMTP_SSL('smtp.gmail.com',465,context=ssl.create_default_context(),timeout=12) as smtp:
        smtp.login(sender,password); smtp.send_message(msg)

def mail_error(e):
    if isinstance(e,smtplib.SMTPAuthenticationError): return 'Gmail rejected the login. Check sender address and Google App Password (not your normal password).'
    if isinstance(e,smtplib.SMTPRecipientsRefused): return 'Recipient address was refused. Check owner email.'
    if isinstance(e,(TimeoutError,OSError)): return 'Cannot connect to Gmail SMTP. Check Internet connection, firewall and port 465.'
    return 'Email service error: '+type(e).__name__

def notify_owner(order):
    if not mail_ready(): return 'Not configured'
    try:
        msg=EmailMessage(); msg['From']=SMTP_EMAIL; msg['To']=OWNER_EMAIL
        msg['Subject']='ExaNot '+order['id']+' - '+('TEST ORDER' if order.get('test') else 'Payment verification required')
        items='\n'.join(f"- {i['title']} | {i.get('exam','')} | {i.get('state','')} | {i.get('year','')} | Rs. {i['price']}" for i in order['items'])
        msg.set_content(f"Order: {order['id']}\nCustomer: {order['name']}\nEmail: {order['email']}\nPhone: {order['phone']}\nClaimed amount: Rs. {order['amount']}\nUPI reference: {order.get('utr') or 'Not requested - match bank credit manually'}\n\n{items}\n\n{'TEST ONLY. No money claimed.' if order.get('test') else 'Payment is not verified. Check the actual bank credit before sending the PDFs.'}")
        with smtplib.SMTP_SSL('smtp.gmail.com',465,context=ssl.create_default_context(),timeout=12) as smtp:
            smtp.login(SMTP_EMAIL,SMTP_PASSWORD); smtp.send_message(msg)
        return 'Sent to owner'
    except Exception as e:
        print('Owner email failed:',mail_error(e),flush=True); return 'Failed - retry: '+mail_error(e)

if not DB.exists():
    DB.write_text((ROOT/'seed.json').read_text(encoding='utf-8'),encoding='utf-8')
def load(): return json.loads(DB.read_text(encoding='utf-8'))
def save(d):
    tmp=DB.with_suffix('.tmp'); tmp.write_text(json.dumps(d,ensure_ascii=False,indent=2),encoding='utf-8'); tmp.replace(DB)
# Upgrade the original default name without resetting existing store data.
with LOCK:
    current=load()
    if current['settings']['brand']=='ExamPrep Notes':
        current['settings']['brand']='ExaNot'
        save(current)

def qr_bytes():
    # Only serve a bounded PNG preview from the explicitly configured path.
    try:
        if not QR_FILE.is_file() or QR_FILE.stat().st_size>5*1024*1024:
            return None
        raw=QR_FILE.read_bytes()
        return raw if raw.startswith(b'\x89PNG\r\n\x1a\n') else None
    except OSError:
        return None

def clean(v,limit=200):
    if not isinstance(v,str): raise ValueError('Invalid text value.')
    v=v.strip()
    if len(v)>limit: raise ValueError('Text is too long.')
    return v
def integer(v,lo,hi):
    if type(v) is not int or not lo<=v<=hi: raise ValueError('Invalid numeric value.')
    return v
def checkout_ready(d): return bool(d['settings']['upi'] and qr_bytes() is not None)

def public(d):
    return {'notes':[{k:v for k,v in n.items() if k not in ('filename','status')} for n in d['notes'] if n['status']=='published'], 'settings':{**{k:d['settings'][k] for k in ('brand','upi','debit')}, 'qrAvailable':checkout_ready(d), 'ready':checkout_ready(d), 'debit':False}}
def find_note(d,id):
    n=next((n for n in d['notes'] if n['id']==id),None)
    if n is None: raise ValueError('Note not found.')
    return n
class Handler(BaseHTTPRequestHandler):
    def reply(self,status,data,ctype='application/json; charset=utf-8',extra=None):
        if isinstance(data,dict) or isinstance(data,list): data=json.dumps(data,ensure_ascii=False).encode()
        elif isinstance(data,str): data=data.encode()
        self.send_response(status); self.send_header('Content-Type',ctype); self.send_header('Content-Length',str(len(data))); self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Referrer-Policy','no-referrer'); self.send_header('X-Frame-Options','DENY')
        for k,v in (extra or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(data)
    def token(self):
        c=SimpleCookie(); c.load(self.headers.get('Cookie','')); return c['ep_session'].value if 'ep_session' in c else ''
    def authorized(self): return self.token() in SESSIONS
    def do_GET(self):
        p=urlsplit(self.path).path
        with LOCK:
            if p in ('/','/admin','/store'):
                f = ROOT / (
    'admin.html' if p == '/admin'
    else 'store.html'
); return self.reply(200,f.read_bytes(),'text/html; charset=utf-8')
            if p=='/payment-qr.png':
                if not self.authorized() and not checkout_ready(load()): return self.reply(404,{'error':'QR is not available.'})
                raw=qr_bytes()
                if raw is None: return self.reply(404,{'error':'Upload a valid merchant PNG at assets/payment-qr.png.'})
                return self.reply(200,raw,'image/png')
            if p=='/api/catalog': return self.reply(200,public(load()))
            if p=='/api/admin': return self.reply(200,{**load(),'configuration':{'mailReady':MAIL_TESTED,'mailStatus':MAIL_STATUS,'owner':OWNER_EMAIL or load()['settings'].get('ownerEmail',''),'sender':SMTP_EMAIL or load()['settings'].get('senderEmail',''),'qrReady':qr_bytes() is not None,'live':checkout_ready(load())}}) if self.authorized() else self.reply(401,{'error':'Please sign in.'})
            if p.startswith('/api/pdf/'):
                if not self.authorized(): return self.reply(401,{'error':'Please sign in.'})
                try: n=find_note(load(),int(p.rsplit('/',1)[1])); f=FILES/f"{n['id']}.pdf"
                except ValueError: return self.reply(404,{'error':'File not found.'})
                if not f.exists(): return self.reply(404,{'error':'No PDF uploaded.'})
                return self.reply(200,f.read_bytes(),'application/pdf',{'Content-Disposition':f'attachment; filename="note-{n["id"]}.pdf"'})
            self.reply(404,{'error':'Not found.'})
    def do_POST(self):
        global OWNER_EMAIL, SMTP_EMAIL, SMTP_PASSWORD, MAIL_TESTED, MAIL_STATUS
        p=urlsplit(self.path).path
        try:
            if self.headers.get('Host') not in (f'{HOST}:{PORT}',f'localhost:{PORT}') or self.headers.get('Origin') not in (f'http://{HOST}:{PORT}',f'http://localhost:{PORT}',None): return self.reply(403,{'error':'Local requests only.'})
            if self.headers.get('Content-Type','').split(';')[0]!='application/json': return self.reply(415,{'error':'JSON required.'})
            length=int(self.headers.get('Content-Length',0))
            if not 0<length<=29_000_000: return self.reply(413,{'error':'Request too large.'})
            b=json.loads(self.rfile.read(length));
            if not isinstance(b,dict): raise ValueError('Invalid request.')
            with LOCK:
                if p=='/api/login':
                    if not secrets.compare_digest(str(b.get('password','')).encode(),PASSWORD.encode()): return self.reply(401,{'error':'Incorrect demo password.'})
                    t=secrets.token_urlsafe(32); SESSIONS.add(t); return self.reply(200,{'ok':True},extra={'Set-Cookie':f'ep_session={t}; HttpOnly; SameSite=Strict; Path=/'})
                if p=='/api/logout':
                    SESSIONS.discard(self.token()); return self.reply(200,{'ok':True},extra={'Set-Cookie':'ep_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/'})
                d=load()
                if p=='/api/order/prepare':
                    ids=b.get('ids'); name=clean(b.get('name',''),100); email=clean(b.get('email',''),254); phone=clean(b.get('phone',''),30)
                    if not name or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email): raise ValueError('Enter your name and a valid email address.')
                    if not re.fullmatch(r'\+?[0-9 ()-]{7,20}',phone) or not 7<=len(re.sub(r'\D','',phone))<=15: raise ValueError('Enter a valid phone number.')
                    if not isinstance(ids,list) or not ids or any(type(i) is not int for i in ids): raise ValueError('Choose notes first.')
                    if not checkout_ready(d): raise ValueError('UPI is disabled or the merchant QR has not been uploaded. Contact the owner before paying.')
                    ns=[find_note(d,i) for i in dict.fromkeys(ids)]
                    if any(n['status']!='published' for n in ns): raise ValueError('A note is no longer available.')
                    amount=sum(n['price'] for n in ns)
                    token=secrets.token_urlsafe(32)
                    draft={'id':'EXN-'+secrets.token_hex(5).upper(),'date':datetime.now(timezone.utc).isoformat(),'name':name,'email':email,'phone':phone,'items':[{k:n[k] for k in ('id','title','price','exam','state','year')} for n in ns],'amount':amount,'method':'UPI QR','utr':'','test':False,'manual':True,'status':'Pending verification','delivery':'Not sent','notification':'Pending','checkout_token':token}
                    d.setdefault('checkout_drafts',{})[token]=draft
                    save(d)
                    return self.reply(200,{'token':token,'id':draft['id'],'amount':amount,'email':email})
                if p=='/api/order':
                    token=clean(b.get('token',''),100)
                    if not token or b.get('confirmed') is not True: raise ValueError('Confirm that you have paid before submitting.')
                    existing=next((o for o in d['orders'] if o.get('checkout_token')==token),None)
                    if existing: return self.reply(200,{'id':existing['id'],'amount':existing['amount'],'notification':existing['notification']=='Sent to owner'})
                    order=d.setdefault('checkout_drafts',{}).pop(token,None)
                    if order is None: raise ValueError('Checkout not found. If you already paid, contact the owner; do not pay again.')
                    order['date']=datetime.now(timezone.utc).isoformat()
                    d['orders'].insert(0,order); save(d)
                    order['notification']=notify_owner(order); save(d)
                    return self.reply(200,{'id':order['id'],'amount':order['amount'],'notification':order['notification']=='Sent to owner'})
                if not self.authorized(): return self.reply(401,{'error':'Please sign in.'})
                if p=='/api/note/save':
                    nid=b.get('id'); old=find_note(d,nid) if nid is not None else None
                    n={'id':old['id'] if old else d['next_id']}
                    for k in ('title','subject','exam','state','desc'): n[k]=clean(b.get(k,''),1500 if k=='desc' else 200)
                    if not all(n[k] for k in ('title','subject','exam','state')): raise ValueError('Complete the required fields.')
                    for k,lo,hi in [('year',1900,2100),('pages',1,100000),('price',0,1000000),('old',0,1000000)]: n[k]=integer(b.get(k),lo,hi)
                    if n['old']<n['price']: raise ValueError('Original price must be at least the selling price.')
                    for k,cat in [('exam','exams'),('state','states'),('year','years')]:
                        if n[k] not in d['categories'][cat]: raise ValueError('Select an existing category.')
                    n['topics']=[clean(t,200) for t in b.get('topics',[]) if isinstance(t,str) and t.strip()][:30]
                    n['color']=old['color'] if old else '#d9eee5'; n['ink']=old['ink'] if old else '#1d6250'
                    n['status']=b.get('status');
                    if n['status'] not in ('draft','published'): raise ValueError('Invalid status.')
                    n['filename']=old.get('filename','') if old else ''
                    if b.get('pdf'):
                        raw=base64.b64decode(b['pdf'],validate=True)
                        if len(raw)>20*1024*1024 or not raw.startswith(b'%PDF-'): raise ValueError('Select a valid PDF up to 20 MB.')
                        n['filename']=clean(b.get('filename','notes.pdf'),250); (FILES/f"{n['id']}.pdf").write_bytes(raw)
                    elif b.get('removePdf'):
                        (FILES/f"{n['id']}.pdf").unlink(missing_ok=True); n['filename']=''
                    if old: d['notes'][d['notes'].index(old)]=n
                    else: d['notes'].append(n); d['next_id']+=1
                elif p=='/api/note/delete':
                    n=find_note(d,b.get('id')); d['notes'].remove(n); (FILES/f"{n['id']}.pdf").unlink(missing_ok=True)
                elif p=='/api/category':
                    cat=b.get('category'); field={'exams':'exam','states':'state','years':'year'}.get(cat)
                    if not field: raise ValueError('Invalid category.')
                    parse=lambda v: integer(v,1900,2100) if cat=='years' else clean(v,100)
                    val=parse(b.get('value')); action=b.get('action'); values=d['categories'][cat]
                    if not val: raise ValueError('Enter a category name.')
                    if action=='add':
                        if val in values: raise ValueError('Category already exists.')
                        values.append(val)
                    elif action=='delete':
                        if val not in values: raise ValueError('Category not found.')
                        if any(n[field]==val for n in d['notes']): raise ValueError('Move or delete notes using this category first.')
                        values.remove(val)
                    elif action=='rename':
                        new=parse(b.get('newValue'))
                        if not new or val not in values or new in values: raise ValueError('Enter a new unique category value.')
                        values[values.index(val)]=new
                        for n in d['notes']:
                            if n[field]==val: n[field]=new
                    else: raise ValueError('Unknown action.')
                elif p=='/api/email/test':
                    owner=clean(b.get('owner',''),254); sender=clean(b.get('sender',''),254)
                    password=clean(b.get('password',''),200).replace(' ','')
                    if not all(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',v) for v in (owner,sender)) or not password: raise ValueError('Enter valid email addresses and a Gmail App Password.')
                    try:
                        send_mail(owner,sender,password,'ExaNot - email connection test','Your ExaNot owner notification connection works. This is a test message, not a customer order.')
                    except Exception as e:
                        return self.reply(400,{'error':mail_error(e)})
                    OWNER_EMAIL,SMTP_EMAIL,SMTP_PASSWORD=owner,sender,password
                    MAIL_TESTED=True; MAIL_STATUS='Test email accepted by Gmail'
                    d['settings']['ownerEmail']=owner; d['settings']['senderEmail']=sender
                elif p=='/api/qr':
                    raw=base64.b64decode(b.get('png',''),validate=True)
                    if len(raw)>5*1024*1024 or not raw.startswith(b'\x89PNG\r\n\x1a\n'): raise ValueError('Choose a valid PNG up to 5 MB.')
                    QR_FILE.parent.mkdir(exist_ok=True); QR_FILE.write_bytes(raw)
                elif p=='/api/order/update':
                    order=next((o for o in d['orders'] if o['id']==b.get('id')),None)
                    if order is None or 'utr' not in order: raise ValueError('Order not found or legacy simulation.')
                    status=b.get('status'); old=order['status']
                    allowed={'Pending verification':('Payment verified','Rejected'),'Payment verified':('Delivered','Rejected'),'Rejected':('Pending verification',),'Delivered':()}
                    if status not in allowed.get(old,()): raise ValueError('Invalid status transition.')
                    order['status']=status; order['delivery']='Sent manually' if status=='Delivered' else 'Not sent'
                elif p=='/api/order/retry':
                    order=next((o for o in d['orders'] if o['id']==b.get('id')),None)
                    if order is None or 'utr' not in order: raise ValueError('Order not found.')
                    order['notification']=notify_owner(order)
                elif p=='/api/settings':
                    for k in ('brand','support','upiId'): d['settings'][k]=clean(b.get(k,''),200)
                    if not d['settings']['brand']: raise ValueError('Store name required.')
                    for k in ('upi','debit'):
                        if type(b.get(k)) is not bool: raise ValueError('Invalid payment setting.')
                        d['settings'][k]=b[k] if k=='upi' else False
                else: return self.reply(404,{'error':'Not found.'})
                save(d); return self.reply(200,{'ok':True})
        except (ValueError,TypeError,KeyError,binascii.Error) as e: self.reply(400,{'error':str(e) or 'Invalid request.'})
        except Exception as e:
            print('Request error:',e); self.reply(500,{'error':'Local server error. Check the terminal.'})
if __name__=='__main__':
    server=ThreadingHTTPServer((HOST,PORT),Handler)
    url=f'http://{HOST}:{PORT}/admin'; print('Admin:',url,'\nStore:',f'http://{HOST}:{PORT}/store','\nLocal server only. Close this window to stop.\n',flush=True)
    print('Open Admin > Settings, upload your QR and test your email connection to enable checkout.',flush=True)
    if os.environ.get('EXAMPREP_NO_BROWSER')!='1': threading.Timer(.5,lambda:webbrowser.open(url)).start()
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()
