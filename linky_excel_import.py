#!/usr/bin/env python3
"""Import manuel Enedis XLSX vers historique P1 Domoticz.

Usage:
  python3 linky_excel_import.py --help
  python3 linky_excel_import.py --check Export_Conso.xlsx
  python3 linky_excel_import.py --export Export_Conso.xlsx

--check : lecture seule. --export : ecriture HTTP et verification jour par jour.
Aucune ecriture SQLite; aucune utilisation de Conso API.
"""
import argparse
import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

# ================== CONFIGURATION A MODIFIER ==============================
DOMOTICZ_URL = 'http://192.168.1.75:8080'  # URL sur le Raspberry Pi (test : port 8081)
DOMOTICZ_IDX = 42                       # IDX du compteur P1 existant
ENEDIS_PRM = '21376845140606'          # PRM du fichier Excel
BACKUP_FILE = '/home/pi/Outils/backup/domoticz_20261212_191739.db'
EXCEL_SHEET = 'Export Consommation Quotidienne'
EXCEL_PRM_CELL = 'C8'
EXCEL_HEADER_ROW = 14
EXCEL_DATE_COLUMN = 'B'
EXCEL_KWH_COLUMN = 'C'
HTTP_TIMEOUT_SECONDS = 25
VERIFY_DELAY_SECONDS = 1
# ===========================================================================
M = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'


def read_excel(filename):
    with zipfile.ZipFile(filename) as z:
        shared=[]
        if 'xl/sharedStrings.xml' in z.namelist():
            root=ET.fromstring(z.read('xl/sharedStrings.xml'))
            shared=[''.join(t.text or '' for t in si.iter(M+'t')) for si in root.findall(M+'si')]
        wb=ET.fromstring(z.read('xl/workbook.xml'))
        relroot=ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
        relations={r.get('Id'):r.get('Target') for r in relroot}
        target=None
        for sheet in wb.find(M+'sheets'):
            if sheet.get('name') == EXCEL_SHEET:
                target=relations[sheet.get(R)]
                break
        if target is None: raise ValueError('Onglet Excel introuvable : '+EXCEL_SHEET)
        name=target.lstrip('/') if target.startswith('/') else 'xl/'+target
        root=ET.fromstring(z.read(name))
        rows={}
        for row in root.iter(M+'row'):
            cells={}
            for cell in row.findall(M+'c'):
                col=cell.get('r').rstrip('0123456789')
                value=cell.find(M+'v')
                if cell.get('t')=='inlineStr': v=''.join(t.text or '' for t in cell.iter(M+'t'))
                elif value is None: v=None
                elif cell.get('t')=='s': v=shared[int(value.text)]
                else: v=value.text
                cells[col]=v
            rows[int(row.get('r'))]=cells
        prm_col=''.join(c for c in EXCEL_PRM_CELL if c.isalpha())
        prm_row=int(''.join(c for c in EXCEL_PRM_CELL if c.isdigit()))
        if str(rows.get(prm_row,{}).get(prm_col,'')).strip()!=ENEDIS_PRM:
            raise ValueError('PRM Excel different de ENEDIS_PRM : import refuse')
        header=rows.get(EXCEL_HEADER_ROW,{})
        if str(header.get(EXCEL_DATE_COLUMN,'')).strip().lower()!='date' or 'kwh' not in str(header.get(EXCEL_KWH_COLUMN,'')).lower():
            raise ValueError('Colonnes Excel inattendues')
        data={}; na=[]
        for n in sorted(rows):
            if n<=EXCEL_HEADER_ROW: continue
            rawdate=rows[n].get(EXCEL_DATE_COLUMN)
            if rawdate is None: continue
            d=None
            for fmt in ('%d/%m/%Y','%Y-%m-%d'):
                try: d=dt.datetime.strptime(str(rawdate)[:10],fmt).date(); break
                except ValueError: pass
            if d is None:
                try: d=(dt.datetime(1899,12,30)+dt.timedelta(days=float(rawdate))).date()
                except (TypeError,ValueError): raise ValueError('Date Excel invalide ligne '+str(n))
            raw=rows[n].get(EXCEL_KWH_COLUMN)
            if raw is None or str(raw).strip().upper() in ('NA','N/A',''):
                na.append(d); continue
            try: wh=Decimal(str(raw).replace(',','.'))*1000
            except InvalidOperation: raise ValueError('Valeur Excel invalide ligne '+str(n))
            if not wh.is_finite() or wh<0 or wh!=wh.to_integral_value():
                raise ValueError('Consommation invalide ligne '+str(n))
            if d in data: raise ValueError('Date Excel en double : '+str(d))
            data[d]=int(wh)
        if not data: raise ValueError('Aucune consommation dans Excel')
        return data,na


def http_json(params):
    url=DOMOTICZ_URL.rstrip('/')+'/json.htm?'+urllib.parse.urlencode(params)
    req=urllib.request.Request(url,headers={'Accept':'application/json','User-Agent':'linky-excel-import/2.0'})
    try:
        with urllib.request.urlopen(req,timeout=HTTP_TIMEOUT_SECONDS) as resp:
            data=json.load(resp)
    except (urllib.error.URLError,ValueError,TimeoutError) as exc:
        raise RuntimeError('Echec HTTP Domoticz : '+str(exc)) from exc
    if not isinstance(data,dict) or data.get('status')!='OK':
        raise RuntimeError('Domoticz ne confirme pas OK : '+str(data)[:250])
    return data


def history():
    result=http_json({'type':'command','param':'graph','idx':DOMOTICZ_IDX,'sensor':'counter','range':'month'}).get('result')
    if not isinstance(result,list) or not result: raise RuntimeError('Historique Domoticz inaccessible')
    out={}
    for row in result:
        d=dt.date.fromisoformat(row['d'][:10])
        wh=Decimal(str(row['v1']))*1000
        if wh!=wh.to_integral_value(): raise RuntimeError('Precision historique inattendue')
        out[d]=int(wh)
    return out


def main():
    ap=argparse.ArgumentParser(description='Import Excel Enedis vers Domoticz P1 IDX 42. Un seul argument de commande.')
    mode=ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check',metavar='FICHIER.xlsx',help='Diagnostic uniquement, aucune modification')
    mode.add_argument('--export',metavar='FICHIER.xlsx',help='Importation reelle via HTTP avec verification')
    args=ap.parse_args()
    filename=args.export or args.check
    if not Path(filename).is_file(): ap.error('Fichier Excel introuvable : '+filename)
    parsed=urllib.parse.urlsplit(DOMOTICZ_URL)
    if parsed.scheme!='http' or parsed.hostname not in ('127.0.0.1','localhost'):
        ap.error('DOMOTICZ_URL doit utiliser HTTP en boucle locale sur le Raspberry Pi')
    if not isinstance(DOMOTICZ_IDX,int) or DOMOTICZ_IDX<1: ap.error('IDX invalide')
    if args.export and (not Path(BACKUP_FILE).is_file() or Path(BACKUP_FILE).stat().st_size<1024*1024):
        ap.error('Sauvegarde de securite introuvable : import bloque')
    data,na=read_excel(filename)
    current=history()
    last=max(current)
    print('MODE :', 'IMPORTATION HTTP' if args.export else 'DIAGNOSTIC SANS ECRITURE')
    print('Domoticz :',DOMOTICZ_URL,'| IDX :',DOMOTICZ_IDX,'| Excel :',len(data),'jours')
    print('Derniere date connue dans le graphique Domoticz :',last)
    candidates=[]
    for d,wh in sorted(data.items()):
        if d in current:
            if current[d]!=wh: raise RuntimeError('CONFLIT sur {} : aucune modification effectuee pour ce jour'.format(d))
            status='DEJA PRESENT'
        elif d<=last: status='DATE NON VERIFIABLE : IGNORE'
        else: status='A IMPORTER'; candidates.append((d,wh))
        print('{} : {:.3f} kWh - {}'.format(d,wh/1000,status))
    if na: print('Jours NA ignores :',', '.join(map(str,na)))
    if not candidates:
        print('Aucun jour a importer.'); return
    if candidates[0][0]!=last+dt.timedelta(days=1):
        raise RuntimeError('Trou entre dernier jour Domoticz et premier candidat')
    for (d,_),(n,_) in zip(candidates,candidates[1:]):
        if n!=d+dt.timedelta(days=1): raise RuntimeError('Jours non consecutifs : import bloque')
    print('TOTAL :',len(candidates),'jours, {:.3f} kWh'.format(sum(wh for _,wh in candidates)/1000))
    if args.check:
        print('Diagnostic termine : aucune ecriture effectuee.'); return
    print('ATTENTION : format historique P1 via HTTP non valide auparavant sur cette version Domoticz.')
    for d,wh in candidates:
        before=history()
        if d in before:
            if before[d]==wh: print(d,'deja present, ignore'); continue
            raise RuntimeError('Conflit avant insertion : '+str(d))
        if max(before)!=d-dt.timedelta(days=1):
            raise RuntimeError('Historique modifie ou date inattendue : '+str(d))
        svalue='{};0;0;0;0;0;{}'.format(wh,d.isoformat())
        http_json({'type':'command','param':'udevice','idx':DOMOTICZ_IDX,'nvalue':0,'svalue':svalue})
        time.sleep(VERIFY_DELAY_SECONDS)
        after=history()
        if after.get(d)!=wh:
            raise RuntimeError('ARRET : insertion non confirmee pour {}. Ne pas relancer automatiquement.'.format(d))
        if any(after.get(day)!=v for day,v in before.items()):
            raise RuntimeError('ARRET : une ancienne valeur historique a change')
        print('VALIDE : {} {:.3f} kWh'.format(d,wh/1000),flush=True)
    print('Importation terminee et verifiee via le graphique Domoticz.')

if __name__=='__main__':
    try: main()
    except (RuntimeError,ValueError,KeyError,zipfile.BadZipFile) as exc:
        print('ERREUR :',exc,file=sys.stderr)
        sys.exit(1)
