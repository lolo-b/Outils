#!/usr/bin/env python3
"""Read-only Enedis -> Domoticz HTTP diagnostic for P1 IDX 42.
No SQLite, no udevice requests, no state files, no writes.
"""
import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

API = 'https://conso.boris.sh/api/consommation_quotidienne'
DOMOTICZ = 'http://192.168.1.75:8080'
PRM = '21376845140606'
IDX = 42

def day(s):
    try: return dt.date.fromisoformat(s)
    except ValueError: raise argparse.ArgumentTypeError('Expected YYYY-MM-DD')

def get_json(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            obj = json.load(r)
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        raise RuntimeError('GET failed: {} ({})'.format(url.split('?')[0], e)) from e
    if not isinstance(obj, dict) or obj.get('status') not in (None, 'OK'):
        raise RuntimeError('Unexpected API response: {}'.format(str(obj)[:250]))
    return obj

def main():
    ap=argparse.ArgumentParser(description='HTTP-only diagnostic; NEVER writes to Domoticz')
    ap.add_argument('--start', type=day, default=dt.date(2026,11,23))
    ap.add_argument('--end', type=day, default=dt.date.today(), help='exclusive (default: today)')
    ap.add_argument('--domoticz', default=DOMOTICZ)
    ap.add_argument('--idx', type=int, default=IDX)
    ap.add_argument('--prm', default=PRM)
    args=ap.parse_args()
    if args.start >= args.end or (args.end-args.start).days > 31:
        ap.error('Choose a range of 1-31 days, with end > start')
    token=os.getenv('ENEDIS_TOKEN','').strip()
    if not token: ap.error('Set ENEDIS_TOKEN environment variable first')
    base=args.domoticz.rstrip('/')
    graph_url=base+'/json.htm?'+urllib.parse.urlencode({'type':'command','param':'graph','idx':args.idx,'sensor':'counter','range':'month'})
    graph=get_json(graph_url)
    if graph.get('status')!='OK' or not isinstance(graph.get('result'),list):
        raise RuntimeError('Domoticz graph API did not return a valid result')
    stored={}
    for row in graph['result']:
        try:
            d=day(row['d']); stored[d]=Decimal(str(row['v1']))*1000
        except (KeyError,ValueError,InvalidOperation,TypeError):
            raise RuntimeError('Unexpected Domoticz graph row: {}'.format(row))
    if not stored:
        raise RuntimeError('Domoticz graph is empty; cannot safely identify missing dates')
    # A month graph is a limited window, NOT a full archive. Refuse to classify
    # dates earlier than the earliest returned date as missing.
    earliest=min(stored)
    if args.start < earliest:
        raise RuntimeError('Graph coverage begins {} but requested start is {}. Narrow --start; do not infer missing dates outside graph coverage.'.format(earliest,args.start))
    print('DIAGNOSTIC ONLY: GET requests; no Domoticz writes or local files.')
    print('Domoticz graph covers {} through {} ({} dated rows)'.format(earliest,max(stored),len(stored)))
    api_points={}
    cursor=args.start
    while cursor<args.end:
        stop=min(cursor+dt.timedelta(days=7),args.end)
        query=urllib.parse.urlencode({'pointId':args.prm,'dateDebut':cursor.isoformat(),'dateFin':stop.isoformat()})
        data=get_json(API+'?'+query,{'Authorization':'Bearer '+token,'Accept':'application/json'})
        if str(data.get('idPrm'))!=args.prm or data.get('pas')!='P1D':
            raise RuntimeError('Unexpected PRM or API interval')
        for group in data.get('grandeur',[]):
            if group.get('grandeurMetier')!='CONS': continue
            if group.get('unite')!='Wh': raise RuntimeError('Unexpected unit: '+str(group.get('unite')))
            for item in group.get('points',[]):
                d=day(item['d'][:10]); wh=Decimal(str(item['v']))
                if not wh.is_finite() or wh<0: raise RuntimeError('Invalid Wh value on '+str(d))
                if cursor<=d<stop:
                    if d in api_points and api_points[d]!=wh: raise RuntimeError('Conflicting values on '+str(d))
                    api_points[d]=wh
        cursor=stop
    missing=[]; different=[]; absent=[]; matched=[]
    cursor=args.start
    print('\nDate         Enedis kWh   Domoticz kWh   Assessment')
    while cursor<args.end:
        a=api_points.get(cursor); b=stored.get(cursor)
        if a is None: status='NO ENEDIS DATA'; absent.append(cursor)
        elif b is None: status='CANDIDATE MISSING'; missing.append(cursor)
        elif a!=b: status='DIFFERENT - REVIEW'; different.append(cursor)
        else: status='MATCH'; matched.append(cursor)
        print('{}   {:>10}   {:>12}   {}'.format(cursor, str(a/1000) if a is not None else '-',str(b/1000) if b is not None else '-',status))
        cursor+=dt.timedelta(days=1)
    print('\nCandidates only (NOT executed):')
    for d in missing:
        wh=api_points[d]
        if wh!=wh.to_integral_value():
            print('{}: noninteger Wh; manual review required'.format(d)); continue
        # Format derived from plugin P1 historical update, requires isolated testing.
        svalue='{};0;0;0;0;0;{}'.format(int(wh),d.isoformat())
        params=urllib.parse.urlencode({'type':'command','param':'udevice','idx':args.idx,'nvalue':0,'svalue':svalue})
        print('{} : {}'.format(d,base+'/json.htm?'+params))
    print('\nSummary: {} candidates, {} matches, {} differences, {} without Enedis data.'.format(len(missing),len(matched),len(different),len(absent)))
    print('CAUTION: candidate URLs are write operations. DO NOT open or execute them against production IDX {}.'.format(args.idx))
    print('The month graph does not prove coverage of all historical dates. No changes made.')

if __name__=='__main__':
    try: main()
    except (RuntimeError, InvalidOperation) as exc:
        print('ERROR:',exc,file=sys.stderr); sys.exit(1)
