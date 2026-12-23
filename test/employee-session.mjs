import {createServer} from 'node:http';
import {spawn} from 'node:child_process';
import assert from 'node:assert/strict';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';

const permissions = ['workspace','upload','annotate','submit'].map(key=>'labeling.'+key);
const server = createServer(async(req,res)=>{
  const token = req.headers.authorization;
  const send = (status,body) => {
    res.writeHead(status,{'content-type':'application/json'});
    res.end(JSON.stringify(body));
  };
  if(!['Bearer fixture','Bearer inactive'].includes(token)) return send(401,{message:'invalid'});
  const path = new URL(req.url,'http://localhost').pathname;
  if(path==='/auth/v1/user') return send(200,{id:'synthetic',app_metadata:{role:token==='Bearer fixture'?'employee':'inactive_employee'}});
  if(path==='/rest/v1/structural_labeling_permissions') return send(200,permissions.map(permission=>({permission})));
  if(path==='/rest/v1/structural_labeling_candidates') return send(200,[]);
  if(path==='/rest/v1/rpc/labeling_employee_transition'){
    let body='';for await(const chunk of req)body+=chunk;
    const data=JSON.parse(body);
    if(data.p_action==='start-labeling'&&data.p_id==='example')return send(200,'labeling-in-progress');
  }
  return send(403,{message:'permission_admin_required'});
});
server.listen(0,'127.0.0.1');
await once(server,'listening');
const port=3127;
const app=spawn(process.execPath,['node_modules/next/dist/bin/next','start','-H','127.0.0.1','-p',String(port)],{
  env:{PATH:process.env.PATH,NEXT_TELEMETRY_DISABLED:'1',NEXT_PUBLIC_SUPABASE_URL:'http://127.0.0.1:'+server.address().port,NEXT_PUBLIC_SUPABASE_ANON_KEY:'fixture'},stdio:'inherit'
});
try{
  const request=(path,token,body)=>fetch('http://127.0.0.1:'+port+'/api/structural-labeling/'+path,{
    headers:token?{authorization:'Bearer '+token,'content-type':'application/json'}:{},
    method:body?'POST':'GET',body:body?JSON.stringify(body):undefined
  });
  for(let i=0;i<60;i++){
    if(app.exitCode!==null)throw Error('server startup failed');
    try{await request('candidates');break;}catch{await delay(150);}
  }
  assert.equal((await request('candidates')).status,401);
  assert.equal((await request('candidates','invalid')).status,401);
  assert.equal((await request('candidates','inactive')).status,403);
  const response=await request('candidates?includeActivity=1','fixture');
  assert.equal(response.status,200);
  assert.deepEqual(await response.json(),{baseRole:'employee',permissions,candidates:[]});
  assert.match(response.headers.get('cache-control'),/no-store/);
  assert.equal((await request('permissions','fixture')).status,403);
  assert.equal((await request('action','fixture',{candidateId:'example',action:'approve'})).status,403);
  const started=await request('action','fixture',{candidateId:'example',action:'start-labeling'});
  assert.deepEqual(await started.json(),{state:'labeling-in-progress'});
  console.log('PASS: simulated employee session, transition and authorization boundaries');
}finally{app.kill();server.close();}
