/** Connected presenter. Delegates payment/persistence/return decisions to the existing CartRay client. */
import {
  loadCatalogue, loadPersistedCart, persistCart, addToCart, cartSnapshot,
  createCheckoutAndStorePending, processCheckoutReturn, pollCheckoutDetails,
  confirmedCheckoutView, expiredCheckoutView, unconfirmedCheckoutView, cancelledCheckoutView,
  loadBrowserAttempt, reconcileBrowserAttempt, checkoutRecoveryPath, browserStorage,
  checkoutRecoveryMessage, checkoutNeedsStoreHelp, repairCheckoutAssistance,
} from './core-storefront.js';

export async function createAdapter(config) {
  if (config.preview !== false) throw new Error('Connected adapter requires a connected build.');
  const source=window.CARTRAY_STOREFRONT;
  if (!source) throw new Error('CartRay storefront configuration is missing.');
  const catalogue=await loadCatalogue(source);
  const currencies=new Set(catalogue.products.map(product=>product.currency));
  if(currencies.size>1)throw new Error('The catalogue must use one checkout currency.');
  let storage=browserStorage();
  const restored=loadPersistedCart(storage,catalogue);
  const cart=restored.cart; let revision=restored.revision;
  const attemptKey='cartray.checkout-attempt.v1';
  let attempt=null;
  let attemptReadUnknown=false;
  let assistanceRecovery=null;
  let guidanceSaveRequestId=null;
  // Reading the attempt again does not establish which saved cart is current.
  let cartRecoveryPending=false;
  const validAttempt = value => value && typeof value.requestId==='string' && /^checkout_[a-f0-9]{32}$/.test(value.requestId)
    && typeof value.catalogueVersion==='string' && Number.isSafeInteger(value.revision) && Array.isArray(value.items)
    && typeof value.permission==='boolean';
  function restoreAttempt(){
    // Finish both reads before changing either record. A failed read is not absence.
    const browserAttempt=loadBrowserAttempt(source,storage);
    let legacy;
    try{legacy=JSON.parse(storage?.getItem(attemptKey)||'null');}catch(error){
      if(checkoutNeedsStoreHelp(browserAttempt?.recovery)){
        const failure=new Error(checkoutRecoveryMessage(browserAttempt.recovery));
        failure.recovery=browserAttempt.recovery;
        failure.attemptRequestId=browserAttempt.payload.checkout_request_id;
        failure.storageRecoveryRequired=true;
        throw failure;
      }
      throw error;
    }
    if(browserAttempt?.payload){
      return {requestId:browserAttempt.payload.checkout_request_id,catalogueVersion:browserAttempt.catalogueVersion,
        revision:browserAttempt.revision,items:browserAttempt.items,
        permission:browserAttempt.payload.review_invitation_opt_in===true,
        wordingVersion:browserAttempt.payload.review_invitation_wording_version,nativeHandover:true,browserAttempt:true,
        hasBrowserChallenge:browserAttempt.payload.browser_challenge!==undefined,recovery:browserAttempt.recovery};
    }
    if(validAttempt(legacy) && legacy.catalogueVersion===catalogue.version)return legacy;
    try {storage?.removeItem(attemptKey);} catch { /* storage is optional */ }
    return null;
  }
  function releaseLegacyAttempt(requestId){
    if(typeof requestId!=='string')return false;
    if(!storage)return attempt?.requestId===requestId;
    try{
      const saved=JSON.parse(storage?.getItem(attemptKey)||'null');
      if(saved===null)return true;
      if(saved.requestId!==requestId)return false;
      storage.removeItem(attemptKey);
      return storage.getItem(attemptKey)===null;
    }catch{return false;}
  }
  function markUnknownState(target,error){
    attemptReadUnknown=true;cartRecoveryPending=true;
    if(checkoutNeedsStoreHelp(error?.recovery))assistanceRecovery=error.recovery;
    if(target)target.attemptPending=true;
  }
  function refreshAttemptState(target){
    try{
      attempt=restoreAttempt();attemptReadUnknown=false;assistanceRecovery=null;target.attemptPending=Boolean(attempt);
      if(attempt)target.state.permission=attempt.permission;
    }catch(error){markUnknownState(target,error);throw error;}
  }
  try{attempt=restoreAttempt();}catch(error){markUnknownState(undefined,error);}
  let knownSession=null;
  if(!attemptReadUnknown){
    try{
      knownSession=await reconcileBrowserAttempt(source,storage);
      if(knownSession?.state==='expired')releaseLegacyAttempt(knownSession.requestId);
      attempt=restoreAttempt();
    }catch(error){markUnknownState(undefined,error);}
  }
  const params=new URLSearchParams(location.search);
  const local=new Map(config.catalogue.products.map(p=>[p.product_key,p]));
  // Theme content contributes presentation only, never a price, product identity or review entitlement.
  const products=catalogue.products.map(p=>{
    const presentation=local.get(p.product_key) || {};
    const cap=presentation.cart_quantity_limit;
    if(cap!==undefined && (!Number.isSafeInteger(cap) || cap<1 || cap>100))
      throw new Error('Invalid product presentation quantity limit.');
    return {...presentation,...p,max_quantity:Math.min(p.max_quantity,cap ?? p.max_quantity),images:Array.isArray(p.images)?p.images:[],image:p.image_url || presentation.image,image_alt:p.image_alt || presentation.image_alt || '',
      slug:presentation.slug,path:source.productPaths?.[p.product_key],category:presentation.category || 'Products',
      review_subject:source.reviewSubjects?.[p.product_key] || null};
  });
  // Presentation limits may narrow an editable cart, never reinterpret a frozen request/return.
  function reconcileEditableCart() {
    let changed=false;
    for(const product of products)if(cart.get(product.product_key)>product.max_quantity){
      cart.set(product.product_key,product.max_quantity);changed=true;
    }
    if(changed){revision++;persistCart(storage,catalogue.version,cart,revision);}
    return changed;
  }
  function readRecoveredCart(){
    try{
      const raw=storage?.getItem('cartray.cart.v1');let invalid=false;
      // Validate one read without allowing the optional-cart loader to remove saved data.
      const saved=loadPersistedCart({getItem:()=>raw,removeItem:()=>{invalid=true;}},catalogue);
      if(invalid&&raw!==null&&raw!==undefined)throw new Error('Invalid saved cart.');
      return saved;
    }catch{
      const error=new Error('Saved cart could not be read. Restore browser storage access and retry.');
      error.cartStateUnknown=true;throw error;
    }
  }
  if(!attempt && !attemptReadUnknown && params.get('checkout')!=='complete')reconcileEditableCart();
  let returnResult=null;
  const adapter={
    preview:false, products, currency:[...currencies][0] || config.gel?.identity?.currency, state:{permission:attempt ? attempt.permission : source.reviewInvitationDefaultChecked===true},
    permissionEnabled:source.reviewInvitationsEnabled===true,
    permissionWording:source.reviewInvitationWording,
    checkoutEnabled:source.checkoutEnabled===true,
    emailRequired:source.checkoutEmailRequired===true,
    checkoutLocked:params.get('checkout')==='complete',
    attemptPending:Boolean(attempt)||attemptReadUnknown,
    get cartRecoveryPending(){return cartRecoveryPending;},
    get checkoutRecovery(){const recovery=assistanceRecovery??attempt?.recovery;return recovery?{message:checkoutRecoveryMessage(recovery),retryAt:recovery.retryAt,requiresStoreHelp:checkoutNeedsStoreHelp(recovery),guidanceSaveRequired:Boolean(guidanceSaveRequestId)}:null;},
    async saveCheckoutGuidance(){
      try{
        const result=await repairCheckoutAssistance(source,browserStorage(),guidanceSaveRequestId);
        guidanceSaveRequestId=null;
        return result;
      }catch(error){
        if(error.assistanceSaveBlocked)guidanceSaveRequestId=null;
        throw error;
      }finally{
        try{
          refreshAttemptState(this);
          if(!checkoutNeedsStoreHelp(attempt?.recovery))guidanceSaveRequestId=null;
        }catch{ /* Preserve the repair outcome and keep unreadable state frozen. */ }
      }
    },
    getCart(){return products.filter(p=>cart.has(p.product_key)).map(p=>({...p,quantity:cart.get(p.product_key)}));},
    count(){return this.getCart().reduce((n,p)=>n+p.quantity,0);},
    subtotal(){return this.getCart().reduce((n,p)=>n+p.quantity*p.amount_minor,0);},
    quantity(key,q){
      if(this.checkoutLocked || this.attemptPending || cartRecoveryPending)return false;
      const p=products.find(x=>x.product_key===key);
      if(!p || !Number.isSafeInteger(q) || q<0)return false;
      if(q===0)cart.delete(key);else cart.set(key,Math.min(q,p.max_quantity));
      revision++;persistCart(storage,catalogue.version,cart,revision);return true;
    },
    add(key){
      const p=products.find(x=>x.product_key===key); if(!p || this.checkoutLocked || this.attemptPending || cartRecoveryPending)return false;
      addToCart(cart,p);revision++;persistCart(storage,catalogue.version,cart,revision);return true;
    },
    setPermission(value){if(!this.checkoutLocked&&!this.attemptPending&&!cartRecoveryPending)this.state.permission=value===true;},
    async checkout({receiptOnly=false,expectedAttemptId=undefined,email=undefined}={}){
      storage=browserStorage();
      if(this.checkoutLocked || !this.checkoutEnabled)throw new Error('Checkout is not available.');
      if(expectedAttemptId!==undefined&&(!receiptOnly||typeof expectedAttemptId!=='string'))throw new Error('Checkout is not available.');
      const permission=this.permissionEnabled?this.state.permission:false;
      // Null is an explicit fresh Checkout; a request ID is the displayed Resume intent.
      const intentId=expectedAttemptId??attempt?.requestId??null;
      const browserIntent=expectedAttemptId!==undefined||attempt?.browserAttempt===true;
      const legacyIntent=attempt?.requestId===intentId&&!attempt?.browserAttempt;
      const legacyContract=legacyIntent?{
        catalogueVersion:attempt.catalogueVersion,revision:attempt.revision,items:JSON.stringify(attempt.items),permission:attempt.permission,
        wordingVersion:attempt.wordingVersion||source.reviewInvitationWordingVersion||'review-invitation-v1',receiptOnly:attempt.nativeHandover!==true,
      }:null;
      const changedAttempt=()=>{
        const error=new Error('The previous checkout changed. Review it before resuming.');
        error.receiptRecoveryRequired=true;return error;
      };
      const checkIntent=()=>{
        if((attempt?.requestId??null)!==intentId||(browserIntent&&!attempt?.browserAttempt))throw changedAttempt();
      };
      let submittedRequestId;
      this.checkoutLocked=true;
      try{
        refreshAttemptState(this);
        checkIntent();
        let cartChanged=false;
        if(!attempt&&cartRecoveryPending){
          const saved=readRecoveredCart();
          cartChanged=saved.revision!==revision||JSON.stringify(cartSnapshot(saved.cart))!==JSON.stringify(cartSnapshot(cart));
          cart.clear();for(const [key,quantity] of saved.cart)cart.set(key,quantity);revision=saved.revision;
          cartRecoveryPending=false;
        }
        const capChanged=!attempt&&reconcileEditableCart();
        if(cartChanged||capChanged){
          const error=new Error('Cart quantities changed. Review your cart before continuing to payment.');
          error.cartReviewRequired=true;throw error;
        }
        const selectedCart=new Map(cart),selectedRevision=revision,snapshot=cartSnapshot(selectedCart);
        const checkLegacySnapshot=()=>{
          if(!legacyContract)return;
          const effectiveWording=attempt?.wordingVersion||(attempt?.browserAttempt?undefined:legacyContract.wordingVersion);
          if(!attempt||attempt.catalogueVersion!==legacyContract.catalogueVersion||attempt.revision!==legacyContract.revision||
              JSON.stringify(attempt.items)!==legacyContract.items||attempt.permission!==legacyContract.permission||
              effectiveWording!==legacyContract.wordingVersion||(legacyContract.receiptOnly&&attempt.hasBrowserChallenge)||
              legacyContract.catalogueVersion!==catalogue.version||legacyContract.revision!==selectedRevision||
              legacyContract.items!==JSON.stringify(snapshot)||legacyContract.permission!==permission)
            throw new Error('A previous checkout may have started. Contact the store before starting another.');
        };
        checkLegacySnapshot();
        const status=await reconcileBrowserAttempt(source,storage);
        if(status&&status.requestId!==intentId)throw changedAttempt();
        if(status?.state==='confirmed'||status?.state==='expired'){
          if(status.state==='expired')releaseLegacyAttempt(status.requestId);
          refreshAttemptState(this);
          return checkoutRecoveryPath(location.pathname,status);
        }
        refreshAttemptState(this);
        checkIntent();checkLegacySnapshot();
        if(source.checkoutEmailRequired===true&&(typeof email!=='string'||!email.trim())){
          const error=new Error('Email is required for checkout.');
          error.checkoutEmailValidation=true;throw error;
        }
        const expectedRequestId=attempt?.browserAttempt?intentId:null;
        if(!attempt){
          if(!selectedCart.size)throw new Error('Checkout is not available.');
          attempt={requestId:`checkout_${crypto.randomUUID().replaceAll('-','')}`,catalogueVersion:catalogue.version,
            revision:selectedRevision,items:snapshot,permission,wordingVersion:source.reviewInvitationWordingVersion || 'review-invitation-v3',nativeHandover:true};
          try {storage?.setItem(attemptKey,JSON.stringify(attempt));} catch { /* retain in memory */ }
        }
        this.attemptPending=true;submittedRequestId=attempt.requestId;
        const result=await createCheckoutAndStorePending({configuration:source,email,
          catalogueVersion:attempt.browserAttempt?attempt.catalogueVersion:catalogue.version,
          cart:attempt.browserAttempt?new Map(attempt.items):selectedCart,
          revision:attempt.browserAttempt?attempt.revision:selectedRevision,
          requestId:submittedRequestId,expectedRequestId,storage,
          receiptOnly,legacyAttempt:legacyContract?.receiptOnly??(attempt.nativeHandover!==true),
          reviewInvitationOptIn:this.permissionEnabled?attempt.permission:undefined,
          reviewInvitationWordingVersion:legacyContract?.wordingVersion || attempt.wordingVersion || source.reviewInvitationWordingVersion || 'review-invitation-v1'});
        releaseLegacyAttempt(submittedRequestId);
        attempt=null;this.attemptPending=false;
        return result.state?checkoutRecoveryPath(location.pathname,result):result.url;
      }catch(error){
        if(error.assistanceSaveBlocked)guidanceSaveRequestId=null;
        else if(checkoutNeedsStoreHelp(error.recovery)&&error.storageRecoveryRequired)guidanceSaveRequestId=error.attemptRequestId;
        if(error.checkoutCode==='email_admission'&&error.checkoutAttemptPreserved===false){
          if(releaseLegacyAttempt(submittedRequestId))attempt=null;
          else{
            // The shared record was retired, but legacy ownership is still unresolved.
            error.checkoutAttemptPreserved=error.preserve_attempt=true;
            error.attempt_state='unresolved';error.storageRecoveryRequired=true;
            error.recovery={code:'email_admission',attempt_state:'unresolved',preserve_attempt:true,retryable:false};
            error.message+=' Browser state could not be cleared. Restore browser storage access and retry.';
          }
        }
        if(error.receiptRecoveryRequired)cartRecoveryPending=true;
        if(error.cartStateUnknown)markUnknownState(this);
        else{
          if(error.storageRecoveryRequired)markUnknownState(this);
          try{refreshAttemptState(this);}catch{ /* Unknown state remains frozen until a successful read. */ }
        }
        this.checkoutLocked=false;throw error;
      }
    },
    async returnState(){
      if(returnResult)return returnResult;
      let sessionId=params.get('session_id');
      let recovered=null;
      if(params.get('checkout')==='cancelled'){
        recovered=knownSession;
        if(!recovered || !['confirmed','expired'].includes(recovered.state)){
          this.checkoutLocked=false;
          if(!attempt && !attemptReadUnknown)history.replaceState(null,'',location.pathname);
          return {state:'cancelled',...cancelledCheckoutView(),
            ...((attempt||attemptReadUnknown)?{message:this.checkoutRecovery?.requiresStoreHelp
              ?this.checkoutRecovery.message
              :'A previous checkout may still be open. Return to your cart to resume the same request.'}:{})};
        }
        sessionId=recovered.sessionId;
        if(recovered.state==='confirmed')history.replaceState(null,'',checkoutRecoveryPath(location.pathname,recovered));
      }
      if(params.get('checkout')!=='complete'&&!recovered)return null;
      const result=await processCheckoutReturn({configuration:source,sessionId,storage,catalogue,cart,revision,
        poll:recovered?async()=>recovered:pollCheckoutDetails});
      const view=result.state==='confirmed'?confirmedCheckoutView(result.cleared,result.receipt,products,result.storageRecoveryRequired):result.state==='expired'?expiredCheckoutView():unconfirmedCheckoutView(result.state);
      this.checkoutLocked=view.checkoutLocked;
      if(result.cleared)revision=0;
      if(result.state==='confirmed'||result.state==='expired'){
        try{
          if(!loadBrowserAttempt(source,storage)){
            // Only the reconciled session proves which legacy request this return owns.
            if(knownSession?.sessionId===sessionId)releaseLegacyAttempt(knownSession.requestId);
            refreshAttemptState(this);
          }
        }catch{markUnknownState(this);}
      }
      // Return polling never reapplies cart preferences: another tab may own newer/frozen state.
      // The next editable cart load applies its presentation cap before showing controls.
      if(result.state==='expired')history.replaceState(null,'',location.pathname);
      const returned={state:result.state||'unavailable',...view,...(result.storageRecoveryRequired?{storageRecoveryRequired:true}:{}),...(result.accessPath?{accessPath:result.accessPath}:{})};
      if(!result.storageRecoveryRequired)returnResult=returned;
      return returned;
    },
  };
  return adapter;
}

