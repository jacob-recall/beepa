import assert from 'node:assert/strict';
import {createCRMState,applyCRMOperation,canonicalCRMJSON} from '../../shared/model/crm.js';
import {ControlDomain} from '../../master/control-domain.mjs';
import {ControlCore} from '../../master/control-core.mjs';

const manager='@manager:test',owner='@david:test',other='@elliot:test';
function fixture(){
 let state=createCRMState({workspace_id:'!crm:test',manager_mxid:manager}),sequence=0;
 const f={now:1700000000000,reads:0};
 const op=(type,entity_id,payload,base_revision=0)=>({schema:1,workspace_id:state.workspace_id,type,entity_id,payload,base_revision,op_id:'op-'+ ++sequence});
 const apply=(operation,code='accepted')=>{const r=applyCRMOperation(state,operation);assert.equal(r.outcome.code,code);state=r.state;return operation;};
 apply(op('person.create','person',{label:'Same shared person'}));
 for(const [suffix,mxid] of [['d',owner],['e',other]]){
  apply(op('binding.create','binding-'+suffix,{person_id:'person',owner_mxid:mxid,generation:'gen',contact:{source:'imessage',network_id:'same@example.com'},contact_version:'$contact-'+suffix}));
  apply(op('list.create','list-'+suffix,{name:'List '+suffix}));
  apply(op('member.set','member-'+suffix,{list_id:'list-'+suffix,person_id:'person',binding_id:'binding-'+suffix}));
 }
 const domain=new ControlDomain({api:async()=>{throw Error('Unexpected network/write');},bootstrap:async()=>{},manager,roster:async()=>({})});
 domain.clock=()=>f.now;domain.state=()=>state;
 domain.liveContact=async binding=>{f.reads++;assert(domain.contacts.some(c=>c.owner_mxid===binding.owner_mxid&&c.contact_version===binding.contact_version));};
 for(const [suffix,mxid] of [['d',owner],['e',other]]){
  domain.accounts.set(mxid,{generation:'gen',journal_epoch:'journal'});
  domain.health.set(mxid,{connected:true,updated_at:f.now});
  domain.contacts.push({owner_mxid:mxid,source:'imessage',network_id:'same@example.com',contact_version:'$contact-'+suffix,person_id:'profile',display_name:'Same name'});
 }
 return Object.assign(f,{domain,op,apply,state:()=>state,change:patch=>Object.assign(f,patch)});
}
{
 const f=fixture(),rows=await f.domain.contactUpdates();assert.equal(rows.length,2);
 assert.deepEqual(rows.map(r=>[r.owner,r.binding_id,r.due_at,r.history_known]),[[owner,'binding-d',null,false],[other,'binding-e',null,false]]);
 assert(rows.every(r=>r.status_label==='No shared conversation linked'&&r.conversation_ids.length===0));
 assert.equal((await f.domain.contactUpdates(null,{owner})).length,1);
 assert.equal((await f.domain.contactUpdates(null,{source:'whatsapp'})).length,0);
 const operation=await f.domain.prepareContactObligation({list_id:'list-d',binding_id:'binding-d',due_at:f.now+60000});f.apply(operation);
 assert.equal(f.reads,1);assert.equal(f.state().lists['list-d'].contact_obligations['binding-d'].created_at,f.now);
 assert.equal((await f.domain.contactUpdates('list-e'))[0].due_at,null,'same person under another account has independent obligations');
 const before=canonicalCRMJSON(f.state());f.apply(operation);assert.equal(canonicalCRMJSON(f.state()),before,'replay is idempotent');
 const snapshot=JSON.parse(JSON.stringify(f.state()));assert.equal(snapshot.lists['list-d'].contact_obligations['binding-d'].due_at,f.now+60000);
 f.change({now:f.now+1000});const snooze=await f.domain.prepareContactObligation({list_id:'list-d',binding_id:'binding-d',snooze_until:f.now+300000});f.apply(snooze);
 assert.equal(snooze.payload.created_at,operation.payload.created_at);assert.equal(snooze.payload.due_at,operation.payload.due_at);
 const resolved=await f.domain.prepareContactObligation({list_id:'list-d',binding_id:'binding-d',resolved:true});f.apply(resolved);
 assert.equal((await f.domain.contactUpdates('list-d'))[0].waiting,'resolved');
 const reopen=await f.domain.prepareContactObligation({list_id:'list-d',binding_id:'binding-d',resolved:false});f.apply(reopen);assert.equal(reopen.payload.created_at,f.now);
}
for(const mutation of ['owner','generation','membership','extra','deadline']){
 const f=fixture(),operation=await f.domain.prepareContactObligation({list_id:'list-d',binding_id:'binding-d'});
 if(mutation==='owner')operation.payload.owner_mxid=other;
 if(mutation==='generation')operation.payload.generation='old';
 if(mutation==='membership')operation.payload.membership_operation='old';
 if(mutation==='extra')operation.payload.room_id='!fake:test';
 if(mutation==='deadline')operation.payload.due_at=-1;
 const result=applyCRMOperation(f.state(),operation);assert.equal(result.outcome.accepted,false,mutation);
}
for(const change of ['revoked','generation','removed','readded','binding-switch','account-excluded']){
 const f=fixture(),operation=await f.domain.prepareContactObligation({list_id:'list-d',binding_id:'binding-d',due_at:f.now+60000});f.apply(operation);
 const pending=await f.domain.prepareContactObligation({list_id:'list-d',binding_id:'binding-d',snooze_until:f.now+120000});
 if(change==='revoked')f.domain.contacts=f.domain.contacts.filter(c=>c.owner_mxid!==owner);
 if(change==='generation')f.domain.accounts.get(owner).generation='replacement';
 if(change==='account-excluded')f.domain.allowedOwner=mxid=>mxid!==owner;
 if(['removed','readded'].includes(change)){
  f.apply(f.op('member.remove','member-d',{list_id:'list-d',person_id:'person'},1));
  if(change==='readded')f.apply(f.op('member.set','member-d',{list_id:'list-d',person_id:'person',binding_id:'binding-d'},2));
 }
 if(change==='binding-switch')f.apply(f.op('member.set','member-d',{list_id:'list-d',person_id:'person',binding_id:'binding-e'},1));
 const rows=await f.domain.contactUpdates('list-d');assert(rows.length===0||rows[0].due_at===null,change+' must not revive a previous account/membership deadline');
 await assert.rejects(f.domain.validateReviewScope({kind:'list',operation:pending}),/unavailable|refused|Assertion/);
}
{
 const f=fixture();f.apply(await f.domain.prepareContactObligation({list_id:'list-d',binding_id:'binding-d',due_at:f.now+60000}));
 const room={id:'!new:test',owner,source:'imessage',profile:'profile'};f.domain.rooms.set(room.id,room);
 let receipt='unknown',timestamp=f.now-10000,trackingFresh=true;
 let mirrored='$sent';f.domain.history=async()=>({messages:[{id:mirrored}]});f.domain.tracking=()=>({fresh:trackingFresh,messages:[{event_id:'$sent',incoming:false,timestamp,delivery:receipt}]});
 assert.equal((await f.domain.contactUpdates('list-d'))[0].waiting,'contact_pending');
 receipt='sent';assert.equal((await f.domain.contactUpdates('list-d'))[0].waiting,'contact_pending','earlier native send cannot satisfy a new task');
 timestamp=f.now+1;trackingFresh=false;assert.equal((await f.domain.contactUpdates('list-d'))[0].waiting,'contact_pending','stale positive evidence does not auto-resolve');
 assert.equal((await f.domain.contactUpdates('list-d'))[0].fresh,false,'source health alone cannot authorize a reminder');
 trackingFresh=true;mirrored='$newer';assert.equal((await f.domain.contactUpdates('list-d'))[0].fresh,false,'tracking must catch up with the latest mirrored message');mirrored='$sent';const [row]=await f.domain.contactUpdates('list-d');assert.equal(row.waiting,'contacted');assert.equal(row.source_evidence.event_id,'$sent');
 assert.equal(f.state().lists['list-d'].contact_obligations['binding-d'].resolved,false,'derived completion never rewrites canonical intent');
}
{
 const f=fixture();f.domain.refresh=async()=>{};f.domain.hydrateAccounts=async()=>{};f.domain.apply=async operation=>{f.apply(operation);return {accepted:true};};
 const core=new ControlCore({path:':memory:',domain:f.domain,clock:()=>f.now,telegram:async()=>{throw Error('No transport authorized in fixture');},model:async()=>{throw Error('No model needed');}});
 try{
  const rows=await core.tool('contact_updates',{owner});assert.equal(rows.length,1);
  const draft=await core.tool('prepare_contact_obligation',{list_id:'list-d',binding_id:'binding-d',due_at:f.now+60000});
  assert.equal((await f.domain.contactUpdates('list-d'))[0].due_at,null,'model can only prepare a review');
  assert(core.review(draft).includes('David'));assert(!core.review(draft).includes(owner));assert.equal((await core.confirm(draft.id)).state,'submitted');
  assert.equal((await f.domain.contactUpdates('list-d'))[0].due_at,f.now+60000);
  assert.equal((await core.confirm(draft.id)).state,'submitted');
 }finally{core.db.close();}
}
console.log('Contact obligations: canonical account-bound dates, shared membership revocation/reassignment, no implicit timers, and exact fresh native completion passed.');

// A recruiting list supplies an explicit sending-account binding. Two accounts
// can discuss the same person without authorizing cross-account history joins.
for (const change of ['stable', 'removed', 'rebound', 'no-rooms']) {
  const f = fixture();
  const room = {id:'!original:test',native:'!native:test',owner,source:'imessage',profile:'profile',title:'Candidate'};
  f.domain.rooms.set(room.id, room);
  f.domain.rooms.set('!second:test', {...room,id:'!second:test',owner:other});
  f.domain.liveRoom = async id => assert.equal(id, room.id);
  f.domain.history = async id => ({
    messages:[{id:'$reply',ts:f.now,version:'v2',text:'Tuesday works for the call.',from_me:false}],
    version:'history-v2',availability:{fresh:true,native_history_complete:false},cursor:null
  });
  f.domain.refresh = async () => {
    if (change === 'removed') f.apply(f.op('member.remove','member-d',{list_id:'list-d',person_id:'person'},1));
    if (change === 'rebound') f.domain.accounts.get(owner).generation = 'replacement';
  };
  if (change === 'no-rooms') f.domain.rooms.delete(room.id);
  const result = f.domain.candidateActivity('list-d','binding-d');
  if (change === 'removed' || change === 'rebound') await assert.rejects(result);
  else {
    const snapshot = await result;
    assert.equal(snapshot.person_id, 'person');
    assert.equal(snapshot.owner, owner);
    assert.equal(snapshot.conversation_count, change === 'no-rooms' ? 0 : 1);
    if (snapshot.conversation_count) {
      assert.equal(snapshot.conversations[0].messages[0].event_id, '$reply');
      assert.equal(snapshot.conversations[0].messages[0].direction, 'incoming');
    }
  }
}

for (const change of ['confirm', 'edited', 'redacted', 'removed', 'room-unshared', 'concurrent-stage']) {
  const f = fixture(), domain = f.domain;
  const room = {id:'!source:test', owner, source:'imessage', profile:'profile', title:'Product chat'};
  domain.rooms.set(room.id, room);
  const item = {id:'$demo', ts:f.now, text:'The prototype is in beta.', version:'a'.repeat(64), from_me:false};
  let messages = [item];
  domain.liveRoom = async id => assert(domain.rooms.has(id));
  domain.history = async () => ({messages, version:'history', availability:{fresh:true}, cursor:null});
  domain.refresh = async () => {};
  domain.apply = async op => { f.apply(op); return {accepted:true}; };
  const core = new ControlCore({path:':memory:',domain,clock:()=>f.now});
  try {
    const args = {list_id:'list-d', binding_id:'binding-d', stage:'Following up', room_id:room.id, event_id:item.id};
    const draft = await core.tool('prepare_candidate_stage', args);
    assert(core.review(draft).includes('prototype is in beta'));
    assert.equal(domain.candidateRoster('list-d').candidates[0].stage,null);
    if (change==='edited') item.version='b'.repeat(64);
    if (change==='redacted') messages=[];
    if (change==='removed') f.apply(f.op('member.remove','member-d',{list_id:'list-d',person_id:'person'},1));
    if (change==='room-unshared') domain.rooms.clear();
    if (change==='concurrent-stage') f.apply({...draft.operation,op_id:'different-review',payload:{...draft.operation.payload,stage:'Introduced'}});
    if (change==='confirm') {
      assert.equal((await core.confirm(draft.id)).state,'submitted');
      assert.equal((await core.confirm(draft.id)).state,'submitted');
      assert.equal((await domain.candidateActivity('list-d','binding-d')).stage,args.stage);
      assert.equal(domain.candidateRoster('list-e').candidates[0].stage,null);
      f.apply(f.op('member.remove','member-d',{list_id:'list-d',person_id:'person'},1));
      f.apply(f.op('member.set','member-d',{list_id:'list-d',person_id:'person',binding_id:'binding-d'},2));
      assert.equal(domain.candidateRoster('list-d').candidates[0].stage,null);
    } else {
      await assert.rejects(core.confirm(draft.id));
      assert(!f.state().operations[draft.operation.op_id]);
    }
  } finally {core.db.close();}
}
{
  const f=fixture(), d=f.domain, room={id:'!product:test',owner,source:'imessage',profile:'profile',title:'Mobile product'};
  d.rooms.set(room.id,room);
  d.liveRoom=async id=>assert.equal(id,room.id);
  d.refresh=async()=>{};
  d.searchHistory=async(id,query)=>{assert.equal(id,room.id);assert.equal(query,'prototype');return {
    messages:[{id:'$prototype',ts:f.now,version:'v',from_me:false,text:'Testing the prototype.'}],
    search:{matched_messages:1},availability:{fresh:false},version:'v',cursor:null};};
  d.history=async(id,limit,cursor)=>{assert.equal(cursor,'page-anchor');return {messages:[],cursor:null,availability:{},version:'v'};};
  assert.equal((await d.candidateActivity('list-d','binding-d',{query:'prototype'})).conversations[0].search.matched_messages,1);
  assert.deepEqual((await d.candidateActivity('list-d','binding-d',{room_id:room.id,cursor:'page-anchor'})).room_ids,[room.id]);
  await assert.rejects(d.candidateActivity('list-d','binding-d',{room_id:'!unrelated:test'}));
}

// The cursor pages over visible bindings. Revoked contacts can occupy either
// side of a page boundary without hiding an eligible person or creating a loop.
{
  const f=fixture(), listId='research-pages', expected=[];
  f.apply(f.op('list.create',listId,{name:'Paged research',purpose:'monitoring'}));
  function checkPages() {
    const rows=[];
    let after='';
    do {
      const page=f.domain.candidateRoster(listId,after);
      assert(page.candidates.length<=50);
      rows.push(...page.candidates.map(row=>row.binding_id));
      if (page.after) {
        assert.equal(page.candidates.length,50);
        assert.equal(page.after,rows.at(-1));
        assert(page.after>after);
      }
      after=page.after;
    } while (after);
    assert.deepEqual(rows,[...expected].sort());
  }
  const boundaries=new Set([0,1,49,50,51,99,100,101]);
  checkPages();
  for (let i=0;i<130;i++) {
    const key=String((i*73)%131).padStart(3,'0'), person='person-'+key, binding='binding-'+key;
    const identity={source:'imessage',network_id:'synthetic-'+key};
    f.apply(f.op('person.create',person,{label:'Contact '+key}));
    f.apply(f.op('binding.create',binding,{person_id:person,owner_mxid:owner,generation:'gen',contact:identity,contact_version:'v1'}));
    f.apply(f.op('member.set','member-'+key,{list_id:listId,person_id:person,binding_id:binding,evidence_only:true}));
    const available=i%9!==3;
    f.domain.contacts.push({...identity,owner_mxid:owner,contact_version:available?'v1':'changed'});
    if (available) expected.push(binding);
    if (boundaries.has(expected.length)) checkPages();
  }
  checkPages();
}

{
  const f=fixture(),d=f.domain;
  d.refresh=async()=>{};
  const rooms=Array.from({length:7},(_,i)=>({id:'!room'+i+':test',native:'!source'+i+':test',owner,source:'imessage',profile:'profile'}));
  for(const r of [...rooms,{...rooms[0],id:'!foreign:test',owner:other}])d.rooms.set(r.id,r);
  let visited=[];
  d.liveRoom=async id=>{visited.push(id);};
  d.history=async()=>({attribution:{counts:{incoming:1,outgoing:2,unknown:0,proposal_marked:1},start:{direction:'outgoing'}}});
  // A repeated binding to the same person's mirrored rooms must not inflate the counts.
  f.apply(f.op('person.create','another',{label:'another'}));
  f.apply(f.op('binding.create','another-binding',{person_id:'another',owner_mxid:owner,generation:'gen',
    contact:{source:'imessage',network_id:'extra@example.com'},contact_version:'$extra'}));
  d.contacts.push({...d.contacts[0],network_id:'extra@example.com',contact_version:'$extra'});
  f.apply(f.op('member.set','another-member',{list_id:'list-d',person_id:'another',binding_id:'another-binding'}));
  const page=await d.centralMessengerUsage('list-d');
  assert.equal(page.total_shared_conversations,7);
  assert.equal(page.page_conversations,5);assert(page.after);
  assert.deepEqual(page.page_accounts,[{owner,conversations:5,messages:15,incoming:5,outgoing:10,
    unknown_direction:0,proposal_marked:5,owner_started:5,other_party_started:0,unknown_start:0}]);
  const last=await d.centralMessengerUsage('list-d',page.after);
  assert.equal(last.after,null);assert.equal(last.page_conversations,2);
  assert.equal(new Set(visited).size,7);assert(!visited.includes('!foreign:test'));
  d.rooms.delete(rooms[0].id);
  await assert.rejects(d.centralMessengerUsage('list-d',page.after),/scope changed/i);
  d.refresh=async()=>d.rooms.clear();
  await assert.rejects(d.centralMessengerUsage('list-d'),/scope changed/i);
}
