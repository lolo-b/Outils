#!/usr/bin/env python3
"""Read-only manual Enedis XLSX -> Domoticz P1 historical import planner.

No API calls to Enedis, no SQLite access, no writes to Domoticz.
Only Python standard library is required. Dates in the Excel export are parsed
from actual Excel cells, not from a CSV conversion.
"""
import argparse
import datetime as dt
from decimal import Decimal, InvalidOperation
import json
import sys
import urllib.parse
import urllib.request
import urllib.error
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

NS={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
    'r':'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
    'p':'http://schemas.openxmlformats.org/package/2006/relationships'}
M='{'+NS['m']+'}'

def text_of(cell, strings):
    if cell is None: return None
    typ=cell.get('t'); v=cell.find(M+'v')
    if typ=='inlineStr': return ''.join(x.text or '' for x in cell.iter(M+'t'))
    if v is None: return None
    if typ=='s': return strings[int(v.text)]
    return v.text

def excel_date(raw):
    if raw is None: raise ValueError('missing date')
    s=str(raw).strip()
    if s.replace('.','',1).isdigit():
        return (dt.datetime(1899,12,30)+dt.timedelta(days=float(s))).date()
    for fmt in ('%d/%m/%Y','%Y-%m-%d','%d-%m-%Y'):
        try: return dt.datetime.strptime(s[:10],fmt).date()
        except ValueError: pass
    raise ValueError('Unrecognized date: '+s)

def read_xlsx(path):
    with zipfile.ZipFile(path) as z:
        strings=[]
        if 'xl/sharedStrings.xml' in z.namelist():
            root=ET.fromstring(z.read('xl/sharedStrings.xml'))
            strings=[''.join(t.text or '' for t in si.iter(M+'t')) for si in root.findall(M+'si')]
        book=ET.fromstring(z.read('xl/workbook.xml'))
        rels=ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
        relmap={r.get('Id'):r.get('Target') for r in rels}
        target=None
        for sh in book.find(M+'sheets'):
            if sh.get('name')=='Export Consommation Quotidienne':
                target=relmap[sh.get('{'+NS['r']+'}id')]
                break
        if not target: raise ValueError('Missing sheet: Export Consommation Quotidienne')
        name=target.lstrip('/') if target.startswith('/') else 'xl/'+target
        root=ET.fromstring(z.read(name))
        rows={}
        for row in root.findall('.//m:sheetData/m:row',NS):
            n=int(row.get('r'))
            cells={c.get('r').rstrip('0123456789'):text_of(c,strings) for c in row.findall(M+'c')}
            rows[n]=cells
        prm=str(rows.get(8,{}).get('C','')).strip()
        if not prm.isdigit() or len(prm)!=14:
            raise ValueError('Invalid or missing PRM in C8: '+prm)
        if str(rows.get(14,{}).get('B','')).strip().lower()!='date':
            raise ValueError('Unexpected column B header on row 14')
        if 'kwh' not in str(rows.get(14,{}).get('C','')).lower():
            raise ValueError('Unexpected column C header: expected kWh')
        data={}; unavailable=[]
        for n in sorted(rows):
            if n<15: continue
            rawdate=rows[n].get('B'); raw=rows[n].get('C')
            if rawdate is None: continue
            d=excel_date(rawdate)
            if raw is None or str(raw).strip().upper() in ('NA','N/A',''):
                unavailable.append(d); continue
            try: wh=Decimal(str(raw).replace(',','.'))*1000
            except InvalidOperation as e: raise ValueError('Invalid kWh on row '+str(n)) from e
            if not wh.is_finite() or wh<0 or wh!=wh.to_integral_value():
                raise ValueError('Invalid / fractional Wh on row '+str(n)+': '+str(raw))
            if d in data and data[d]!=int(wh):
                raise ValueError('Conflicting duplicate date '+str(d))
            data[d]=int(wh)
        if not data: raise ValueError('No valid daily consumption rows')
        return prm,data,unavailable

def get_domoticz(base,idx):
    url=base.rstrip('/')+'/json.htm?'+urllib.parse.urlencode({'type':'command','param':'graph','idx':idx,'sensor':'counter','range':'month'})
    try:
        with urllib.request.urlopen(urllib.request.Request(url,headers={'Accept':'application/json'}),timeout=20) as resp:
            payload=json.load(resp)
    except (urllib.error.URLError,ValueError) as e: raise RuntimeError('Domoticz graph GET failed: '+str(e)) from e
    if payload.get('status')!='OK' or not isinstance(payload.get('result'),list):
        raise RuntimeError('Unexpected Domoticz graph response')
    history={}
    for r in payload['result']:
        d=dt.date.fromisoformat(r['d'][:10]); val=Decimal(str(r['v1']))*1000
        if val!=val.to_integral_value(): raise RuntimeError('Unexpected Domoticz units on '+str(d))
        history[d]=int(val)
    if not history: raise RuntimeError('Empty graph; refusing to classify missing dates')
    return history

def main():
    ap=argparse.ArgumentParser(description='Read-only Enedis XLSX / Domoticz HTTP comparison')
    ap.add_argument('xlsx',help='Enedis Export_Conso.xlsx')
    ap.add_argument('--domoticz',default='http://192.168.1.75:8080')
    ap.add_argument('--idx',type=int,default=42)
    ap.add_argument('--prm',default='21376845140606')
    args=ap.parse_args()
    if not Path(args.xlsx).is_file(): ap.error('Excel file not found')
    prm,excel,unavailable=read_xlsx(args.xlsx)
    if prm!=args.prm: raise RuntimeError('PRM mismatch: Excel does not match expected meter')
    stored=get_domoticz(args.domoticz,args.idx)
    earliest=min(stored)
    print('READ-ONLY MODE: no Enedis API calls, no SQLite, no Domoticz writes.')
    print('PRM:',prm,'| IDX:',args.idx)
    print('Excel:',len(excel),'daily values; range',min(excel),'to',max(excel))
    print('Domoticz month graph:',len(stored),'values; range',min(stored),'to',max(stored))
    print('\nDATE        EXCEL kWh    DOMOTICZ kWh    STATUS')
    counts={}; candidates=[]
    for d,wh in sorted(excel.items()):
        old=stored.get(d)
        if old is not None: status='ALREADY PRESENT' if old==wh else 'DIFFERENT - DO NOT OVERWRITE'
        elif d<earliest: status='OUTSIDE GRAPH COVERAGE - UNKNOWN'
        else: status='CANDIDATE MISSING'; candidates.append((d,wh))
        counts[status]=counts.get(status,0)+1
        print('{}   {:>9.3f}    {:>11}    {}'.format(d,wh/1000,'{:.3f}'.format(old/1000) if old is not None else '-',status))
    for d in unavailable: print(d,'NA in Excel - skipped')
    print('\nCandidates for later isolated testing (NOT EXECUTED):')
    for d,wh in candidates:
        # Based on the historical P1 plugin structure; not validated for HTTP insertion.
        svalue='{};0;0;0;0;0;{}'.format(wh,d.isoformat())
        print(d, 'svalue='+svalue)
    print('\nSummary:',counts,'| NA:',len(unavailable))
    print('IMPORTANT: Historical HTTP insertion format remains unvalidated. No write command is executed.')

if __name__=='__main__':
    try: main()
    except (ValueError,RuntimeError,zipfile.BadZipFile,KeyError) as e:
        print('ERROR:',e,file=sys.stderr); sys.exit(1)
