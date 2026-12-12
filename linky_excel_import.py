#!/usr/bin/env python3
"""Import manuel Excel Enedis -> historique Domoticz P1.
--check FICHIER.xlsx : lecture seule; --export FICHIER.xlsx : ecriture HTTP.
Python standard uniquement. Ne modifie jamais SQLite directement.
"""
import argparse
import base64
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

# ================= CONFIGURATION NON SENSIBLE =================
DOMOTICZ_URL = 'http://127.0.0.1:8080'
DOMOTICZ_IDX = 42
ENEDIS_PRM = '21376845140606'
BACKUP_FILE = '/home/pi/Outils/backup/domoticz_20261212_191739.db'
ENV_FILE = '/home/pi/.env'
EXCEL_SHEET = 'Export Consommation Quotidienne'
EXCEL_PRM_CELL = 'C8'
EXCEL_HEADER_ROW = 14
EXCEL_DATE_COLUMN = 'B'
EXCEL_KWH_COLUMN = 'C'
HTTP_TIMEOUT = 25
VERIFY_DELAY = 1
# Variables sensibles dans /home/pi/.env : DOMOTICZ_USER, DOMOTICZ_PASSWORD
# ==============================================================
M='{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
R='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'


def credentials():
    """Read only named keys; do not execute or print .env content."""
    p=Path(ENV_FILE)
    if not p.is_file(): raise RuntimeError('Fichier .env introuvable : '+str(p))
    # Avoid accidental disclosure of secrets via permissive file mode.
    if p.stat().st_mode & 0o077:
        raise RuntimeError('Permissions .env trop larges : executer chmod 600 '+str(p))
    values={}
    for lineno,line in enumerate(p.read_text(encoding='utf-8-sig').splitlines(),1):
        line=line.strip()
        if not line or line.startswith('#'): continue
        if line.startswith('export '): line=line[7:].strip()
        if '=' not in line: continue
        key,value=line.split('=',1)
        key=key.strip()
        if key not in ('DOMOTICZ_USER','DOMOTICZ_PASSWORD'): continue
        value=value.strip()
        if len(value)>=2 and value[0] in ('"',"'") and value[-1]==value[0]:
            value=value[1:-1]
        values[key]=value
    user=os.environ.get('DOMOTICZ_USER') or values.get('DOMOTICZ_USER','')
    password=os.environ.get('DOMOTICZ_PASSWORD') or values.get('DOMOTICZ_PASSWORD','')
    if not user or not password:
        raise RuntimeError('Ajouter DOMOTICZ_USER et DOMOTICZ_PASSWORD dans '+ENV_FILE)
    return user,password


def excel_data(filename):
    with zipfile.ZipFile(filename) as z:
        strings=[]
        if 'xl/sharedStrings.xml' in z.namelist():
            root=ET.fromstring(z.read('xl/sharedStrings.xml'))
            strings=[''.join(t.text or '' for t in si.iter(M+'t')) for si in root.findall(M+'si')]
        wb=ET.fromstring(z.read('xl/workbook.xml'))
        rels={r.get('Id'):r.get('Target') for r in ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))}
        target=None
        for sh in wb.find(M+'sheets'):
            if sh.get('name')==EXCEL_SHEET: target=rels[sh.get(R)]; break
        if not target: raise ValueError('Onglet Excel introuvable : '+EXCEL_SHEET)
        name=target.lstrip('/') if target.startswith('/') else 'xl/'+target
        rows={}
        for row in ET.fromstring(z.read(name)).iter(M+'row'):
            cells={}
            for c in row.findall(M+'c'):
                col=c.get('r').rstrip('0123456789')
                v=c.find(M+'v')
                if c.get('t')=='inlineStr': value=''.join(t.text or '' for t in c.iter(M+'t'))
                elif v is None: value=None
                elif c.get('t')=='s': value=strings[int(v.text)]
                else: value=v.text
                cells[col]=value
            rows[int(row.get('r'))]=cells
        col=''.join(x for x in EXCEL_PRM_CELL if x.isalpha())
        n=int(''.join(x for x in EXCEL_PRM_CELL if x.isdigit()))
        if str(rows.get(n,{}).get(col,'')).strip()!=ENEDIS_PRM:
            raise ValueError('PRM Excel different du PRM configure')
        header=rows.get(EXCEL_HEADER_ROW,{})
        if str(header.get(EXCEL_DATE_COLUMN,'')).lower()!='date' or 'kwh' not in str(header.get(EXCEL_KWH_COLUMN,'')).lower():
            raise ValueError('Colonnes Excel inattendues')
        data={}; na=[]
        for n in sorted(rows):
            if n<=EXCEL_HEADER_ROW: continue
            rawdate=rows[n].get(EXCEL_DATE_COLUMN)
            if rawdate is None: continue
            day=None
            for fmt in ('%d/%m/%Y','%Y-%m-%d'):
                try: day=dt.datetime.strptime(str(rawdate)[:10],fmt).date(); break
                except ValueError: pass
            if day is None:
                try: day=(dt.datetime(1899,12,30)+dt.timedelta(days=float(rawdate))).date()
                except (TypeError,ValueError): raise ValueError('Date invalide ligne '+str(n))
            raw=rows[n].get(EXCEL_KWH_COLUMN)
            if raw is None or str(raw).strip().upper() in ('NA','N/A',''):
                na.append(day); continue
            try: wh=Decimal(str(raw).replace(',','.'))*1000
            except InvalidOperation: raise ValueError('Valeur invalide ligne '+str(n))
            if not wh.is_finite() or wh<0 or wh!=wh.to_integral_value():
                raise ValueError('Consommation invalide ligne '+str(n))
            if day in data: raise ValueError('Date en double : '+str(day))
            data[day]=int(wh)
        if not data: raise ValueError('Aucune consommation trouvee')
        return data,na


def api(params, auth):
    url=DOMOTICZ_URL.rstrip('/')+'/json.htm?'+urllib.parse.urlencode(params)
    encoded=base64.b64encode((auth[0]+':'+auth[1]).encode('utf-8')).decode('ascii')
    req=urllib.request.Request(url,headers={'Accept':'application/json','User-Agent':'linky-excel-import/3.0','Authorization':'Basic '+encoded})
    try:
        with urllib.request.urlopen(req,timeout=HTTP_TIMEOUT) as response: data=json.load(response)
    except urllib.error.HTTPError as e:
        raise RuntimeError('Domoticz HTTP {} (verifier identifiants/permissions)'.format(e.code)) from e
    except (urllib.error.URLError,ValueError,TimeoutError) as e:
        raise RuntimeError('Echec HTTP Domoticz : '+str(e)) from e
    if not isinstance(data,dict) or data.get('status')!='OK':
        raise RuntimeError('Domoticz ne confirme pas OK : '+str(data)[:200])
    return data


def history(auth):
    result=api({'type':'command','param':'graph','idx':DOMOTICZ_IDX,'sensor':'counter','range':'month'},auth).get('result')
    if not isinstance(result,list) or not result: raise RuntimeError('Historique Domoticz inaccessible')
    out={}
    for row in result:
        day=dt.date.fromisoformat(row['d'][:10])
        wh=Decimal(str(row['v1']))*1000
        if wh!=wh.to_integral_value(): raise RuntimeError('Precision Domoticz inattendue')
        out[day]=int(wh)
    return out


def main():
    ap=argparse.ArgumentParser(description='Import manuel Excel Enedis vers compteur P1 Domoticz. --check ou --export avec un fichier.')
    modes=ap.add_mutually_exclusive_group(required=True)
    modes.add_argument('--check',metavar='FICHIER.xlsx',help='Diagnostic sans ecriture')
    modes.add_argument('--export',metavar='FICHIER.xlsx',help='Importation historique HTTP reelle')
    args=ap.parse_args()
    filename=args.check or args.export
    if not Path(filename).is_file(): ap.error('Fichier Excel introuvable : '+filename)
    parsed=urllib.parse.urlsplit(DOMOTICZ_URL)
    if parsed.scheme!='http' or parsed.hostname not in ('localhost','127.0.0.1'):
        ap.error('DOMOTICZ_URL doit pointer vers HTTP localhost sur le Raspberry Pi')
    if args.export and (not Path(BACKUP_FILE).is_file() or Path(BACKUP_FILE).stat().st_size<1024*1024):
        ap.error('Sauvegarde introuvable, import bloque')
    data,na=excel_data(filename)
    auth=credentials()
    stored=history(auth)
    latest=max(stored)
    print('MODE :', 'IMPORTATION' if args.export else 'DIAGNOSTIC SANS ECRITURE')
    print('IDX',DOMOTICZ_IDX,'|',len(data),'jours Excel | derniere date du graphique',latest)
    candidates=[]
    for day,wh in sorted(data.items()):
        if day in stored:
            if stored[day]!=wh: raise RuntimeError('CONFLIT historique sur '+str(day))
            status='DEJA PRESENT'
        elif day<=latest: status='NON VERIFIABLE : IGNORE'
        else: status='A IMPORTER'; candidates.append((day,wh))
        print('{} : {:.3f} kWh - {}'.format(day,wh/1000,status))
    if na: print('Jours NA ignores :',', '.join(map(str,na)))
    if not candidates: print('Aucun jour a importer.'); return
    if candidates[0][0]!=latest+dt.timedelta(days=1): raise RuntimeError('Trou apres la derniere date Domoticz')
    for (d,_),(n,_) in zip(candidates,candidates[1:]):
        if n!=d+dt.timedelta(days=1): raise RuntimeError('Jours non consecutifs : import refuse')
    print('CANDIDATS :',len(candidates),'jours, {:.3f} kWh'.format(sum(wh for _,wh in candidates)/1000))
    if args.check: print('Diagnostic termine : aucune ecriture.'); return
    print('ATTENTION : le format historique P1 via HTTP reste non valide sur cette version Domoticz.')
    for day,wh in candidates:
        before=history(auth)
        if day in before:
            if before[day]==wh: print(day,'deja present'); continue
            raise RuntimeError('Conflit avant insertion '+str(day))
        if max(before)!=day-dt.timedelta(days=1): raise RuntimeError('Historique modifie, arret')
        svalue='{};0;0;0;0;0;{}'.format(wh,day.isoformat())
        api({'type':'command','param':'udevice','idx':DOMOTICZ_IDX,'nvalue':0,'svalue':svalue},auth)
        time.sleep(VERIFY_DELAY)
        after=history(auth)
        if after.get(day)!=wh: raise RuntimeError('Insertion non confirmee pour {}. Ne pas relancer aveuglement.'.format(day))
        if any(after.get(d)!=v for d,v in before.items()): raise RuntimeError('Ancienne valeur modifiee, arret')
        print('VALIDE :',day,wh,'Wh',flush=True)
    print('Importation terminee et verifiee.')

if __name__=='__main__':
    try: main()
    except (RuntimeError,ValueError,KeyError,zipfile.BadZipFile) as e:
        print('ERREUR :',e,file=sys.stderr); sys.exit(1)
