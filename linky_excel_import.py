#!/usr/bin/env python3
"""Manual Enedis Excel -> Domoticz P1 historical import, IDX 42.

Python standard library only. Default: dry-run. --apply enables HTTP writes.
Never opens or writes the Domoticz SQLite database. Never contacts Conso API.
"""
import argparse
import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from pathlib import Path

M='{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
R='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
# ============================================================================
# CONFIGURATION - MODIFIER CETTE SECTION SI LE MATERIEL OU DOMOTICZ CHANGE
# ============================================================================
DOMOTICZ_HOST = "192.168.1.75"          # Domoticz local sur le Raspberry Pi
DOMOTICZ_PORT = 8080                 # 8080 production ; 8081 instance de test
DOMOTICZ_SCHEME = "http"             # "http" (local) ou "https"
DOMOTICZ_IDX = 42                    # IDX du dispositif P1 Smart Meter
ENEDIS_PRM = "21376845140606"      # PRM / PDL a 14 chiffres
EXCEL_FILENAME = "Export_Conso.xlsx" # Fichier dans le meme dossier que le script
EXCEL_SHEET = "Export Consommation Quotidienne"
EXCEL_PRM_CELL = "C8"
EXCEL_HEADER_ROW = 14
EXCEL_DATE_COLUMN = "B"
EXCEL_KWH_COLUMN = "C"
BACKUP_FILE = "/home/pi/Outils/backup/domoticz_20261212_191739.db"
HTTP_TIMEOUT_SECONDS = 25
VERIFY_DELAY_SECONDS = 1
GRAPH_RANGE = "month"               # Periode API graph de Domoticz
P1_TYPE = 250                       # Type du compteur Linky existant
P1_SUBTYPE = 1                      # Sous-type Energy
# ============================================================================

DEFAULT_DOMOTICZ_URL = f"{DOMOTICZ_SCHEME}://{DOMOTICZ_HOST}:{DOMOTICZ_PORT}"


def read_excel(path):
    with zipfile.ZipFile(path) as z:
        ss=[]
        if 'xl/sharedStrings.xml' in z.namelist():
            root=ET.fromstring(z.read('xl/sharedStrings.xml'))
            ss=[''.join(t.text or '' for t in si.iter(M+'t')) for si in root.findall(M+'si')]
        wb=ET.fromstring(z.read('xl/workbook.xml'))
        relroot=ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
        rels={e.get('Id'):e.get('Target') for e in relroot}
        target=None
        for sh in wb.find(M+'sheets'):
            if sh.get('name')==EXCEL_SHEET:
                target=rels[sh.get(R)]
                break
        if not target: raise ValueError('Sheet Export Consommation Quotidienne missing')
        filename=target.lstrip('/') if target.startswith('/') else 'xl/'+target
        sheet=ET.fromstring(z.read(filename))
        rows={}
        for row in sheet.iter(M+'row'):
            cells={}
            for c in row.findall(M+'c'):
                col=c.get('r').rstrip('0123456789')
                v=c.find(M+'v')
                if c.get('t')=='inlineStr': value=''.join(t.text or '' for t in c.iter(M+'t'))
                elif v is None: value=None
                elif c.get('t')=='s': value=ss[int(v.text)]
                else: value=v.text
                cells[col]=value
            rows[int(row.get('r'))]=cells
        prm=str(rows.get(int(''.join(filter(str.isdigit, EXCEL_PRM_CELL))),{}).get(''.join(filter(str.isalpha, EXCEL_PRM_CELL)),'')).strip()
        if prm!=ENEDIS_PRM: raise ValueError('PRM mismatch in Excel')
        if str(rows.get(EXCEL_HEADER_ROW,{}).get(EXCEL_DATE_COLUMN,'')).strip().lower()!='date' or 'kwh' not in str(rows.get(EXCEL_HEADER_ROW,{}).get(EXCEL_KWH_COLUMN,'')).lower():
            raise ValueError('Unexpected Excel columns B/C at row 14')
        result={}; na=[]
        for n in sorted(rows):
            if n<=EXCEL_HEADER_ROW: continue
            rawdate=rows[n].get(EXCEL_DATE_COLUMN)
            if rawdate is None: continue
            if str(rawdate).replace('.','',1).isdigit():
                day=(dt.datetime(1899,12,30)+dt.timedelta(days=float(rawdate))).date()
            else:
                day=None
                for fmt in ('%d/%m/%Y','%Y-%m-%d'):
                    try: day=dt.datetime.strptime(str(rawdate)[:10],fmt).date(); break
                    except ValueError: pass
                if day is None: raise ValueError('Invalid date at Excel row {}'.format(n))
            raw=rows[n].get(EXCEL_KWH_COLUMN)
            if raw is None or str(raw).strip().upper() in ('NA','N/A',''):
                na.append(day); continue
            try: wh=Decimal(str(raw).replace(',','.'))*1000
            except InvalidOperation: raise ValueError('Invalid consumption at Excel row {}'.format(n))
            if not wh.is_finite() or wh<0 or wh!=wh.to_integral_value():
                raise ValueError('Invalid Wh at Excel row {}'.format(n))
            if day in result: raise ValueError('Duplicate Excel date {}'.format(day))
            result[day]=int(wh)
        if not result: raise ValueError('No daily data in Excel')
        return result,na


def http_json(url):
    req=urllib.request.Request(url,headers={'Accept':'application/json','User-Agent':'linky-excel-import/1.0'})
    try:
        with urllib.request.urlopen(req,timeout=HTTP_TIMEOUT_SECONDS) as response:
            data=json.load(response)
    except (urllib.error.URLError,ValueError,TimeoutError) as exc:
        raise RuntimeError('HTTP request failed: {}'.format(exc)) from exc
    if not isinstance(data,dict) or data.get('status')!='OK':
        raise RuntimeError('Domoticz did not return status OK: {}'.format(str(data)[:300]))
    return data


def graph(base):
    url=base+'/json.htm?'+urllib.parse.urlencode({'type':'command','param':'graph','idx':DOMOTICZ_IDX,'sensor':'counter','range':GRAPH_RANGE})
    data=http_json(url)
    if not isinstance(data.get('result'),list) or not data['result']:
        raise RuntimeError('No graph data for IDX 42')
    values={}
    for row in data['result']:
        day=dt.date.fromisoformat(row['d'][:10]); wh=Decimal(str(row['v1']))*1000
        if wh!=wh.to_integral_value(): raise RuntimeError('Unexpected Domoticz precision')
        values[day]=int(wh)
    return values


def main():
    ap=argparse.ArgumentParser(description='Manual Excel import into existing Domoticz P1 IDX 42; dry-run by default')
    ap.add_argument('xlsx', nargs='?', default=str(Path(__file__).resolve().parent / EXCEL_FILENAME), help='Enedis Excel export')
    ap.add_argument('--domoticz',default=DEFAULT_DOMOTICZ_URL)
    ap.add_argument('--apply',action='store_true',help='ENABLE historical HTTP writes')
    ap.add_argument('--confirm',default='',help='Required with --apply: IMPORT_IDX42')
    ap.add_argument('--backup',default=BACKUP_FILE,help='Existing verified production backup')
    args=ap.parse_args()
    base=args.domoticz.rstrip('/')
    if not (urllib.parse.urlsplit(base).hostname in ('127.0.0.1','localhost') and urllib.parse.urlsplit(base).scheme in ('http','https')):
        ap.error('Only loopback Domoticz URL allowed (run on Raspberry Pi)')
    if args.apply:
        if args.confirm!='IMPORT_IDX42': ap.error('--apply requires --confirm IMPORT_IDX42')
        if not Path(args.backup).is_file() or Path(args.backup).stat().st_size<1024*1024:
            ap.error('Verified backup file not found; refusing writes')
    excel,na=read_excel(args.xlsx)
    existing=graph(base)
    latest=max(existing)
    print('Mode:', 'HTTP IMPORT ENABLED' if args.apply else 'DRY-RUN (no writes)')
    print('IDX 42 | Excel {} days | graph {} days, latest {}'.format(len(excel),len(existing),latest))
    print('NOTE: graph is a limited period; only dates AFTER its latest recorded date can be considered.')
    candidates=[]
    for day,wh in sorted(excel.items()):
        if day in existing:
            if existing[day]!=wh: raise RuntimeError('Existing value differs on {}; refusing import'.format(day))
            print('{} {:7.3f} kWh ALREADY PRESENT'.format(day,wh/1000))
        elif day<=latest:
            print('{} {:7.3f} kWh UNKNOWN (inside/older than graph period), SKIPPED'.format(day,wh/1000))
        else:
            print('{} {:7.3f} kWh CANDIDATE'.format(day,wh/1000)); candidates.append((day,wh))
    if na: print('Excel NA dates (never treated as zero):',', '.join(map(str,na)))
    if not candidates:
        print('No eligible new days. No writes.'); return
    if candidates[0][0]!=latest+dt.timedelta(days=1):
        raise RuntimeError('Gap after latest Domoticz date; refusing import')
    for (d,_),(next_d,_) in zip(candidates,candidates[1:]):
        if next_d!=d+dt.timedelta(days=1): raise RuntimeError('Non-consecutive candidate dates; refusing import')
    print('Eligible:',len(candidates),'days; total {:.3f} kWh'.format(sum(v for _,v in candidates)/1000))
    if not args.apply:
        print('Dry-run complete. Use --apply --confirm IMPORT_IDX42 only after accepting HTTP historical insertion risk.')
        return
    # The P1 historical format is derived from the installed plugin. The HTTP
    # endpoint has not been validated on this Domoticz build. Stop on any mismatch.
    for day,wh in candidates:
        before=graph(base)
        if day in before:
            if before[day]==wh:
                print(day,'already inserted; skip'); continue
            raise RuntimeError('Conflict before write on {}'.format(day))
        if max(before)!=day-dt.timedelta(days=1):
            raise RuntimeError('Graph boundary changed; stop before {}'.format(day))
        svalue='{};0;0;0;0;0;{}'.format(wh,day.isoformat())
        url=base+'/json.htm?'+urllib.parse.urlencode({'type':'command','param':'udevice','idx':DOMOTICZ_IDX,'nvalue':0,'svalue':svalue})
        print('Sending historical update for',day,flush=True)
        http_json(url)
        time.sleep(VERIFY_DELAY_SECONDS)
        after=graph(base)
        if after.get(day)!=wh:
            raise RuntimeError('STOP: write response OK but historical graph does not match {} (expected {} Wh, found {}). Do not retry blindly.'.format(day,wh,after.get(day)))
        if any(after.get(d)!=v for d,v in before.items()):
            raise RuntimeError('STOP: existing historical graph values changed during import')
        print('VERIFIED:',day,'=',wh,'Wh',flush=True)
    print('Import completed. Historical values verified through Domoticz graph.')

if __name__=='__main__':
    try: main()
    except (RuntimeError,ValueError,KeyError,zipfile.BadZipFile) as exc:
        print('ERROR:',exc,file=sys.stderr); sys.exit(1)
