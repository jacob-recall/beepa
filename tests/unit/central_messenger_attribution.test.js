import assert from 'node:assert/strict';
import {acceptanceFixture} from '../fixtures/control_acceptance.mjs';

const h=acceptanceFixture(),domain=h.domain;
try {
  const id='!ada-elliot:fixture', r=domain.room(id), events=h.events.get(id);
  events[0].content['com.jkali.from_proposal']='$review';
  const initial=await domain.history(id,1);
  assert.equal(initial.conversation.attributed_to,'central_messenger');
  assert.deepEqual(initial.attribution.counts,{incoming:0,outgoing:20,unknown:0,proposal_marked:1});
  assert.equal(initial.attribution.start.event_id,events[0].event_id);
  assert.equal(initial.attribution.start.attribution_basis,'proposal_reference');
  assert.equal(initial.messages[0].attribution_basis,'shared_conversation');
  // A newly imported older message moves the first observation. A reference on
  // an incoming event grants no extra credit, and stale native evidence cannot prove the opener.
  events.push({...events[0],event_id:'$older',origin_server_ts:h.now-30000,
    content:{...events[0].content,'com.jkali.from_me':false}});
  events.push({...events[0],event_id:'$unknown',content:{msgtype:'m.text',body:'direction unavailable'}});
  const search=await domain.searchHistory(id,'unavailable');
  assert.equal(search.attribution.first_observed.event_id,'$older');
  assert.equal(search.attribution.start,null);
  assert.deepEqual(search.attribution.counts,{incoming:1,outgoing:20,unknown:1,proposal_marked:1});
  events.push({...events[0],event_id:'$remove',type:'m.room.redaction',redacts:events[0].event_id});
  events.push({...events[1],event_id:'$edit',content:{msgtype:'m.text',body:'edited',
    'm.relates_to':{rel_type:'m.replace',event_id:events[1].event_id}}});
  const final=await domain.history(id,1);
  assert.deepEqual(final.attribution.counts,{incoming:1,outgoing:19,unknown:1,proposal_marked:0});
  domain.histories.clear();
  assert.deepEqual((await domain.history(id,1)).attribution,final.attribution);
  assert.equal(final.attribution.owner,r.owner);
  const usage=await domain.centralMessengerUsage(null);
  assert.equal(usage.scope,'all_shared');
  assert.equal(usage.total_shared_conversations,2,'shared rooms count before any candidate is enrolled');
  assert.deepEqual(usage.conversations_by_owner.map(a=>a.conversations),[1,1]);
  assert.equal(usage.page_accounts.find(a=>a.owner===r.owner).unknown_start,1);
  assert.equal(usage.page_accounts.find(a=>a.owner!==r.owner).other_party_started,1);
  assert(!JSON.stringify(usage).includes('exact message'));
  domain.allowedOwner=o=>o===r.owner;
  assert.equal((await domain.centralMessengerUsage(null)).total_shared_conversations,1);
  assert.equal(h.writes.length,0);
} finally {h.close();}
