import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
import {test,finish} from '../testing/harness.mjs';
// Inline synthetic requests: fake stand-ins and the public test card only. No HAR fixture.
const vault={'4242424242424242':'4111111111111111','999':'123'};
const form={content_type:'form',pan_fields:'["card.number"]',cvc_fields:'["card.cvv"]',path_glob:'/v1/checkouts/*'};
const json={content_type:'json',pan_fields:'[["card","number"]]',cvc_fields:'[["card","cvc"]]',path_glob:'/v1/payments'};
const formInput={path:'/v1/checkouts/fixture',headers:[['Content-Type','application/x-www-form-urlencoded; charset=UTF-8']],vault,inputs:form};
const jsonInput={path:'/v1/payments',headers:[['Content-Type','application/json']],vault,inputs:json};
export async function run(){
 await test('generic-reveal','form-spaced-pan-and-cvc','reveal.star',{...formInput,body:'card.number=4242+4242+4242+4242&card.cvv=999&note=a%2Bb+c%26d'},
  {verify:r=>{assert.equal(r.body,'card.number=4111111111111111&card.cvv=123&note=a%2Bb+c%26d');assert.deepEqual(r.reveals,['4242424242424242','999']);}});
 await test('generic-reveal','form-cvc-only','reveal.star',{...formInput,body:'card.cvv=999&card.expiryMonth=03'},
  {verify:r=>{assert.equal(r.body,'card.cvv=123&card.expiryMonth=03');assert.deepEqual(r.reveals,['999']);}});
 for(const [name,input] of [
  ['nested-path',{...formInput,path:'/v1/checkouts/fixture/logs',body:'card.number=4242424242424242'}],
  ['other-content-type',{...formInput,headers:[['Content-Type','text/plain']],body:'card.number=4242424242424242'}],
  ['blank-and-masked',{...formInput,body:'card.number=&card.cvv=%E2%80%A2%E2%80%A2%E2%80%A2'}],
 ])await test('generic-reveal',name,'reveal.star',input,{verify:r=>{assert.equal(r.body,input.body);assert.deepEqual(r.reveals,[]);}});
 await test('generic-reveal','json-fields','reveal.star',{...jsonInput,body:'{"card":{"number":"4242424242424242","cvc":"999","exp_month":"03"},"note":"a+b c&d"}'},
  {verify:r=>{assert.deepEqual(JSON.parse(r.body),{card:{number:'4111111111111111',cvc:'123',exp_month:'03'},note:'a+b c&d'});assert.deepEqual(r.reveals,['4242424242424242','999']);}});
 await test('generic-reveal','vault-failure','reveal.star',{...formInput,body:'card.number=4242424242424242',vault:{}},{error:'ALIAS_UNAVAILABLE'});
 await test('generic-reveal','bad-config','reveal.star',{...formInput,inputs:{...form,content_type:'xml'},body:'card.number=4242424242424242'},{error:'GENERIC_REVEAL_BAD_CONFIG'});
}
if(import.meta.url===pathToFileURL(process.argv[1]).href){await run();await finish();}
