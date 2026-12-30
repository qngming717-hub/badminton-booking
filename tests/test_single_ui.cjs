// Offline UI checks. Requests never reach the reservation service.
const assert = require('node:assert/strict');
const {chromium} = require('playwright-core');
const html = require('node:fs').readFileSync(require('node:path').join(__dirname,'..','ui.html'),'utf8');

(async()=>{
  const browser=await chromium.launch({headless:true});
  try {
    const page=await browser.newPage({viewport:{width:1120,height:820}});
    page.setDefaultTimeout(4000);
    const errors=[], requests=[];
    let refreshes=0, unknown=[], noVouchers=false, gridFailure=false;
    page.on('pageerror',e=>errors.push(e.message));
    const now=Date.now()/1000;
    const accounts=Array.from({length:8},(_,k)=>({user:'demo'+k, logged:true}));
    const results=accounts.map((a,k)=>({i:k+1,acct:a.user,field:'羽毛球09-'+(k%4+1),
      begin:k<4?'16:30':'17:30',end:k<4?'17:30':'18:30',oid:k<7?'test'+k:null,
      status:k<7?'confirmed':'unmatched',msg:'demo'}));
    const rows=['16:30','17:30'].map((begin,n)=>({begin,end:n?'18:30':'17:30',
      cells:{'09':results.slice(n*4,n*4+4).map(r=>({FieldName:r.field,BeginTime:r.begin,EndTime:r.end,avail:r.i===8}))},
      free:{'09':n}}));
    const state={accounts,login:{running:false,logs:[]},server_epoch:now,local_epoch:now,offset:0,
      grid:{fetched_epoch:now,courts:['09'],rows},job:{results,state:'done',logs:[],target:{assign:[]}}};
    await page.route('**/*',async route=>{
      const req=route.request(), path=new URL(req.url()).pathname;
      if(path==='/api/grid'){refreshes++; if(gridFailure) return route.fulfill({json:{ok:false}});}
      if(path==='/api/availability') return route.fulfill({json:{ok:true,checked_at:Date.now()/1000,
        statuses:accounts.map((a,i)=>unknown.includes(i+1)?'unknown':state.job.results.find(r=>r.i===i+1)?.ok ||
          state.job.results.find(r=>r.i===i+1)?.status==='confirmed'?'confirmed':'available')}});
      if(path==='/api/vouchers_today' && noVouchers) return route.fulfill({json:{ok:false,vouchers:[]}});
      if(path==='/') return route.fulfill({contentType:'text/html',body:html});
      if(req.method()==='POST' && path!=='/api/grid') requests.push([path,req.postDataJSON()]);
      const vouchers=state.job.results.slice(0,7).map(r=>({FieldName:r.field, BeginTime:r.begin, EndTime:r.end,
        acct_index:r.i,acct:r.acct,OID:r.oid}));
      await route.fulfill({json:path==='/api/state'?state:{ok:true,vouchers,days:[],day:'2026-12-30',
        metrics:{login:[]},runs:[],extras:[],events:[]}});
    });
    await page.goto('http://localhost/');
    await page.waitForSelector('#comboAccounts button[data-i="8"]:enabled');
    assert.equal(await page.locator('#comboAccounts [aria-pressed=true]').getAttribute('data-i'),'8');
    assert.equal(await page.locator('#comboAccounts button:disabled').count(),7);
    await page.click('#gridTable td[data-r="1"]');
    assert.equal(await page.locator('#gridTable td.sel').count(),1);
    assert.equal(await page.locator('#selPanel button.primary').getAttribute('data-field'),'羽毛球09-4');
    page.once('dialog',d=>d.dismiss());
    await page.click('#btnBook');
    assert.equal(requests.length,0);
    await page.click('#batchMode');
    await page.click('#gridTable td[data-r="0"]');
    assert(await page.isDisabled('#btnBook'));
    await page.click('#jobMap button.unmatched');
    assert.equal(await page.locator('#comboAccounts [aria-pressed=true]').getAttribute('data-i'),'8');
    assert(await page.isEnabled('#btnBook'));
    await page.click('#todayMap button.missing');
    assert(await page.isEnabled('#btnBook'));
    page.once('dialog',d=>d.accept());
    await page.click('#btnBook');
    await page.waitForSelector('#btnBook:disabled');
    assert.deepEqual(requests,[['/api/book-combo',{assign:[{i:8,user:'demo7',field:'羽毛球09-4',
      begin:'17:30',end:'18:30'}],gap:1,fetched_epoch:now}]]);
    assert.deepEqual(errors,[]);
    console.log('Offline tablet UI passed, 1 simulated request, only account 8, 09-4.');
    state.job={state:'idle',logs:[],results:[]};
    for(const row of rows){
      row.cells['09'].forEach(it=>it.avail=true);
      row.free['09']=4;
      row.cells['04']=[{...row.cells['09'][0],FieldName:'羽毛球04-1'}];
      row.free['04']=1;
    }
    state.grid.courts=['04','09'];
    state.grid.fetched_epoch=now+1;
    await page.reload();
    await page.waitForSelector('#comboAccounts button[data-i="8"]:enabled');
    await page.click('#comboAccounts button[data-i="2"]');
    await page.click('#comboAccounts button[data-i="5"]');
    await page.click('#comboAccounts button[data-i="8"]');
    await page.click('#gridTable td[data-r="0"][data-c="09"]');
    for(const q of [2,4])await page.click('#selPanel [data-field="羽毛球09-'+q+'"]');
    assert(await page.isDisabled('#btnBook'));
    await page.click('#gridTable td[data-r="1"][data-c="04"]');
    assert(await page.isEnabled('#btnBook'));
    const numbers=()=>page.locator('#pairList select').evaluateAll(list=>list.map(el=>Number(el.value)));
    assert.deepEqual(await numbers(),[2,5,8]);
    await page.click('#pairList [data-remove="1"]');
    assert.deepEqual(await numbers(),[2,8]);
    await page.click('#gridTable td[data-r="0"][data-c="09"]');
    await page.click('#selPanel [data-field="羽毛球09-4"]');
    assert.deepEqual(await numbers(),[2,8,5]);
    await page.click('#comboAccounts [data-i="8"]');
    assert.deepEqual(await numbers(),[2,0,5]);
    await page.click('#comboAccounts [data-i="8"]');
    assert.deepEqual(await numbers(),[2,8,5]);
    await page.selectOption('#pairList [data-pos="1"]','5');
    assert.deepEqual(await numbers(),[2,5,8]);
    await page.selectOption('#pairList [data-pos="1"]','8');
    assert.deepEqual(await numbers(),[2,8,5]);
    await page.click('#randomUsers');
    const shuffled=await numbers();
    assert.deepEqual([...shuffled].sort(),[2,5,8]);
    assert.notDeepEqual(shuffled,[2,8,5]);
    await page.fill('#gap','12');
    page.once('dialog',d=>d.accept());
    await page.click('#btnBook');
    await page.waitForFunction(()=>document.querySelector('#btnBook').disabled);
    assert.equal(requests.length,2);
    assert.equal(requests[1][0],'/api/book-combo');
    assert.equal(requests[1][1].gap,12);
    assert.deepEqual(requests[1][1].assign.map(r=>r.i),shuffled);
    assert.deepEqual(requests[1][1].assign.map(r=>r.field),['羽毛球09-2','羽毛球04-1','羽毛球09-4']);
    await page.click('#clearChoices');
    for(const n of [0,1]) await page.click('#gridTable td[data-r="'+n+'"][data-c="04"]');
    await page.click('#randomUsers');
    assert.equal(new Set(await numbers()).size,2);
    await page.click('#batchMode');
    await page.click('#gridTable td[data-r="0"][data-c="09"]');
    assert(await page.isEnabled('#btnBook'));
    await page.click('#comboMode');
    assert.equal((await numbers()).length,2);
    const keep=(await numbers())[1];
    rows[0].cells['04'][0].avail=false;
    state.grid.fetched_epoch=now+2;
    await page.waitForFunction(()=>document.querySelectorAll('#pairList select').length===1);
    assert(await page.isDisabled('#btnBook'));
    assert.deepEqual(errors,[]);
    assert.deepEqual(await numbers(),[keep]);
    assert((await page.textContent('#gridStatus')).includes('更新'));
    noVouchers=true;unknown=[2];
    await page.reload();
    await page.waitForSelector('#comboAccounts [data-i="8"]:enabled');
    assert(await page.isDisabled('#comboAccounts [data-i="2"]'));
    await page.click('#batchMode');
    await page.click('#gridTable td[data-r="0"][data-c="09"]');
    assert(await page.isDisabled('#btnBook'));
    unknown=[];
    await page.click('#checkAccounts');
    await page.waitForSelector('#comboAccounts [data-i="2"]:enabled',{state:'attached'});
    rows[1].begin='18:30';rows[1].end='19:30';state.grid.fetched_epoch=now+3;
    await page.waitForFunction(()=>document.querySelector('#gridTable').textContent.includes('19:30'));
    // The first slot is still selected. A second click would deselect it.
    assert.equal(await page.locator('#gridTable td.sel[data-r="0"]').count(),1);
    assert(await page.isDisabled('#btnBook'));
    assert((await page.textContent('#selPanel')).includes('连续'));
    await page.click('#comboMode');
    await page.selectOption('#gridInterval','60');
    const before=refreshes;
    const old=Date.now()/1000-100;
    state.grid.fetched_epoch=old;
    await page.waitForFunction(()=>document.querySelector('#gridStatus').textContent.includes('更新'));
    await page.waitForTimeout(1800);
    assert.equal(refreshes,before+1);
    gridFailure=true;
    await page.click('#btnGrid');
    await page.waitForFunction(()=>document.querySelector('#gridHint').textContent.includes('刷新失败'));
    gridFailure=false;
    state.grid.fetched_epoch=now+5;
    await page.waitForFunction(()=>!document.querySelector('#gridHint').textContent.includes('刷新失败'));
    assert.deepEqual(errors,[]);
    console.log('Mixed courts and hours, swap, random pairing, submit, batch toggle and stale grid passed.');
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1;});
