import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
import vm from 'node:vm';

const source=(await readFile(new URL('../examples/ep-uat/uat.mjs',import.meta.url),'utf8')).replace("import './catalogue.mjs';",'');

for(const state of [null,'pending','confirmed','expired','unknown','missing-session'])test(`legacy EP cart handles ${state??'redirect'} checkout response`,async()=>{
  class Element {
    children=[];listeners={};textContent='';
    append(...items){this.children.push(...items);}
    replaceChildren(){this.children=[];}
    setAttribute(){}
    addEventListener(name,handler){this.listeners[name]=handler;}
  }
  const cart=new Element(),storage=new Map([['ep-uat-test-cart-v1',JSON.stringify({'171':1})]]),navigations=[];
  const document={querySelector:selector=>selector==='#uat-test-products'?{textContent:JSON.stringify([{source_id:171,title:'Synthetic',amount_minor:100}])}
    :selector==='#uat-cart'?cart:null,querySelectorAll:()=>[],createElement:()=>new Element(),createTextNode:text=>text};
  let posts=0;
  vm.runInNewContext(source,{document,window:{},sessionStorage:{getItem:key=>storage.get(key)??null,setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)},
    crypto:{randomUUID:()=> 'request-1234567890'},URL,location:{assign:url=>navigations.push(url)},fetch:async(url,request)=>{
      if(url==='/__uat/context')return {ok:true};
      posts++;assert.equal(url,'/__uat/checkout');assert.equal(JSON.parse(request.body).request_id,'request-1234567890');
      return {ok:true,status:200,json:async()=>state==='missing-session'?{state:'pending'}:state?{state,session_id:'cs_test_1'}:{url:'https://checkout.stripe.com/test',session_id:'cs_test_1'}};
    }});
  await new Promise(setImmediate);
  const button=cart.children.find(node=>node.listeners?.click);
  await button.listeners.click();
  assert.deepEqual(navigations,['unknown','missing-session'].includes(state)?[]:[state?'/uat-return/':'https://checkout.stripe.com/test']);
  assert.equal(posts,1);assert.equal(storage.get('ep-uat-test-request-v1'),'request-1234567890');
  assert.ok(storage.get('ep-uat-test-cart-v1'),'checkout response alone never clears the cart or grants files');
});
