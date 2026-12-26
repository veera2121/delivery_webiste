/* Gateway parameters originate in the existing Flask /payment/create API.
   Success is passed to existing server verification, never treated as paid here. */
(() => {
  "use strict";
  let active = null;
  let sdkPromise = null;
  function loadSDK() {
    if (typeof window.Razorpay === "function") return Promise.resolve();
    if (!sdkPromise) sdkPromise = new Promise((resolve,reject)=>{
      const script=document.createElement("script");
      script.src="https://checkout.razorpay.com/v1/checkout.js";
      const timer=setTimeout(()=>{script.remove();reject(new Error("Payment gateway timed out"));},15000);
      script.onload=()=>{clearTimeout(timer);typeof window.Razorpay==="function"?resolve():reject(new Error("Payment gateway unavailable"));};
      script.onerror=()=>{clearTimeout(timer);reject(new Error("Unable to load payment gateway"));};
      document.head.append(script);
    }).catch(e=>{sdkPromise=null;throw e;});
    return sdkPromise;
  }
  window.RucHiGoWebPayments = {
    open(raw, callback) {
      if(active)throw new Error("Payment already active");
      const options=JSON.parse(raw);
      if(!/^rzp_(test|live)_/.test(options.key||"")||
         !/^order_[A-Za-z0-9]+$/.test(options.order_id||"")||
         !Number.isSafeInteger(Number(options.amount))||Number(options.amount)<=0||
         options.currency!=="INR")throw new Error("Invalid payment parameters");
      const payment={rzp:null,settled:false,lastFailure:null};active=payment;
      function finish(kind,value){
        if(payment.settled)return;
        payment.settled=true;if(active===payment)active=null;
        callback(kind,JSON.stringify(value));
      }
      loadSDK().then(()=>{
        if(payment.settled)return;
        // Pass existing options/config/prefill from the app, not arbitrary callbacks
        // or callback_url. Only send the actual signed response to Dart.
        delete options.callback_url;
        delete options.redirect;
        options.handler=response=>finish("success",{
          razorpay_payment_id:String(response.razorpay_payment_id||""),
          razorpay_order_id:String(response.razorpay_order_id||""),
          razorpay_signature:String(response.razorpay_signature||"")
        });
        options.modal={...(options.modal||{}),ondismiss:()=>finish("error",{
          message:payment.lastFailure||"Payment window closed. Verify status before retrying."
        })};
        payment.rzp=new window.Razorpay(options);
        payment.rzp.on("payment.failed",response=>{
          // Checkout itself may retry. Do not mark the order failed or
          // fire a second completion callback while the modal is open.
          payment.lastFailure=String(response?.error?.description||"Payment not completed.");
        });
        payment.rzp.open();
      }).catch(()=>finish("error",{message:"Could not open payment. Check order payment status."}));
    },
    close(){
      const p=active;if(!p)return;p.settled=true;active=null;
      try {p.rzp?.close();}catch(_){}
    }
  };
})();
