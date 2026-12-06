"""Development evaluation of coverage/mutation feedback; SWE-bench stays E2E protocol."""

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
from urllib.request import urlopen
from uuid import uuid4

from acceptance_recovery import Client
from evaluate_selftest import DATASET_URL, percentile, suite
from quality_cases import custom_cases
from repair_quality import assess, targets_for_patch
from repair_snapshot import apply_candidate, collect_patch, init_workspace, pasted_snapshot, run_suite


def summary(records, total):
    import statistics
    result = {}
    for arm in ("minimal", "quality"):
        rows = [r for r in records if r["arm"] == arm]
        times = [r["seconds"] for r in rows]
        q = [r["verification"].get("test_quality", {}) for r in rows]
        result[arm] = {"completed": len(rows), "total": total,
            "independent_passed": sum(r["hidden"]["exit"] == 0 and r["hidden"]["count"] > 0 for r in rows),
            "platform_passed": sum(r["state"] == "passed" for r in rows),
            "execution_failed": sum(r["state"] == "failed" for r in rows),
            "median_seconds": statistics.median(times) if times else None,
            "p95_seconds": percentile(times,.95),
            "mean_model_calls": statistics.mean(r["verification"].get("usage",{}).get("model_calls",0) for r in rows) if rows else None,
            "supplements": sum(len(x.get("supplements",[])) for x in q),
            "quality_status": {status: sum(x.get("status")==status for x in q) for status in sorted({x.get("status","disabled") for x in q})},
            "generated_tests_reference_passed": sum(r.get("reference_generated",{}).get("exit")==0
                and r.get("reference_generated",{}).get("count",0)>0 for r in rows),
        }
    return result


async def main(args):
    root=args.output.resolve();root.mkdir(parents=True,exist_ok=True)
    cases=custom_cases()
    dataset=root/'humanevalpack-python.parquet'
    if not dataset.exists():
        previous=Path('/data/zjr/cloud_code_repair/checks/selftest_20261123/final/paired20/humanevalpack-python.parquet')
        if previous.exists():dataset.write_bytes(previous.read_bytes())
        else:
            with urlopen(DATASET_URL,timeout=40) as response:dataset.write_bytes(response.read(2000000))
    import pyarrow.parquet as pq
    selected={0,3,4,8,10,13,17,18}
    for row in pq.read_table(dataset).to_pylist():
        if int(row['task_id'].split('/')[-1]) in selected:
            cases.append({'id':row['task_id'].replace('/','-'),'source':row['prompt']+row['buggy_solution'],
                          'canonical':row['prompt']+row['canonical_solution'],'issue':'Repair app.py to satisfy the specified behavior. '+row['instruction'],
                          'tests':suite(row,'example_test','Examples'),'hidden':suite(row,'test','Heldout')})
    if args.custom_only:cases=cases[:4]
    manifest={'scope':'self-testing module development, not SWE-bench end-to-end score',
              'cases':[c['id'] for c in cases],'self_designed':[c['id'] for c in cases[:4]],
              'public_dataset':{'name':'HumanEvalPack Python','sha256':hashlib.sha256(dataset.read_bytes()).hexdigest()},
              'arms':['minimal','quality'],'trials':1,'shared_call_budget':12,'max_seconds_per_task':480,
              'feedback_rounds':2,'mutation_sample_limit':16,'reference_not_sent_to_model':True}
    (root/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    client=Client(args.port);client.login(args.platform.resolve(),'alice')
    records=[];report={'status':'preflight','started_at':datetime.now(timezone.utc).isoformat(),'manifest':manifest,'records':records}
    def save():
        report['summary']=summary(records,len(cases))
        tmp=root/'module-quality.tmp';tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2));tmp.replace(root/'module-quality.json')
    for case in cases:
        case_dir=root/'heldout'/case['id'];case_dir.mkdir(parents=True,exist_ok=True)
        checks=case_dir/'checks';checks.mkdir(exist_ok=True);(checks/'test_hidden.py').write_text(case['hidden'])
        for label,source in [('original',case['source']),('reference',case['canonical'])]:
            workspace=case_dir/label;init_workspace(pasted_snapshot('app.py',source),workspace)
            result=await run_suite(workspace,['discover','-s','/checks','-p','test_hidden.py','-v'],checks)
            (case_dir/(label+'.json')).write_text(json.dumps(result,indent=2))
            if (label=='reference' and result['exit']!=0) or (label=='original' and result['exit']==0):
                raise RuntimeError('Label preflight failed: '+case['id']+'/'+label)
    pending=[];report['status']='evaluation';save()
    try:
        for index,case in enumerate(cases):
            for arm in (['minimal','quality'] if index%2==0 else ['quality','minimal']):
                task=await asyncio.to_thread(client.request,'tasks',{'project':'paste','filename':'app.py','code':case['source'],
                    'tests':case['tests'],'issue':case['issue'],'self_test':True,'test_quality':arm=='quality','request_key':uuid4().hex})
                pending.append((task['id'],arm,case))
        while pending:
            for item in list(pending):
                key,arm,case=item;task=await asyncio.to_thread(client.request,'tasks/'+key)
                if task['state'] in ('queued','running','cancelling'):continue
                pending.remove(item);directory=root/'heldout'/case['id']
                checks=directory/(arm+'-generated');checks.mkdir(exist_ok=True)
                verification=task['verification'] or {};selftest=verification.get('self_test',{})
                if selftest.get('code'):(checks/'test_reproduction.py').write_text(selftest['code'])
                for additional in verification.get('test_quality',{}).get('supplements',[]):
                    (checks/additional['filename']).write_text(additional['code'])
                with tempfile.TemporaryDirectory(dir=directory,prefix='patch-') as temp:
                    workspace=Path(temp);blob=pasted_snapshot('app.py',case['source'],case['tests']);init_workspace(blob,workspace)
                    protected=True
                    if task['has_patch']:
                        with client.http.open(client.base+'tasks/'+key+'/patch',timeout=10) as response:patch=response.read()
                        (directory/(arm+'.patch')).write_bytes(patch);protected=apply_candidate(workspace,patch)
                    collect_patch(workspace)
                    hidden=await run_suite(workspace,['discover','-s','/checks','-p','test_hidden.py','-v'],directory/'checks')
                    audit,_=await assess(workspace,checks,directory/(arm+'-audit'),targets_for_patch(workspace))
                reference=await run_suite(directory/'reference',['discover','-s','/checks','-p','test*.py','-v'],checks)
                record={'id':key,'case':case['id'],'arm':arm,'state':task['state'],'note':task['note'],
                        'seconds':task['finished']-task['started'],'verification':verification,'hidden':hidden,
                        'reference_generated':reference,'audit':audit,'original_tests_preserved':protected}
                records.append(record);print(json.dumps({'completed':len(records),'total':2*len(cases),'case':case['id'],
                    'arm':arm,'hidden_passed':hidden['exit']==0,'state':task['state'],'quality':verification.get('test_quality',{}).get('status')}),flush=True);save()
            if pending:await asyncio.sleep(2)
        report.update(status='complete',finished_at=datetime.now(timezone.utc).isoformat());save()
        print(json.dumps(report['summary'],indent=2),flush=True)
    finally:
        for key,*_ in pending:await asyncio.to_thread(client.request,'tasks/'+key+'/cancel',{})


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',type=int,required=True)
    parser.add_argument('--platform',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--custom-only',action='store_true')
    asyncio.run(main(parser.parse_args()))
