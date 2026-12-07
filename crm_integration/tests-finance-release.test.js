const assert = require("node:assert/strict");
const test = require("node:test");
const finance=require("./public/js/finance_release.js");

test("only explicitly eligible orders reach the manual confirmation",()=>{
 assert.deepEqual(finance.eligibleNames([{name:"A",can_release:true},{name:"B",can_release:false},{name:"C"}]),["A"]);
});

test("zero-amount orders display the server reason and stay out of the confirmation", () => {
 const reason = "ERP 订单金额为零，无法推送 MES。";
 const zero = { name: "SO-ZERO", can_release: false, reason_code: "ZERO_ORDER_TOTAL", reason, grand_total: 0, currency: "MXN", sync_status: "Failed" };
 const eligible = { name: "SO-POSITIVE", can_release: true };
 assert.deepEqual(finance.eligibleNames([zero, eligible]), ["SO-POSITIVE"]);
 const drawer = finance.rowsHTML([zero]);
 assert.match(drawer, /SO-ZERO/);
 assert.match(drawer, /0\.00 MXN/);
 assert.match(drawer, /ERP 订单金额为零，无法推送 MES/);
});

test("a fresh amount and permission review supersede an older zero-total batch result", () => {
 const result = { name: "SO-ZERO", state: "failed", reason_code: "ZERO_ORDER_TOTAL", message: "ERP 订单金额为零，无法推送 MES。" };
 const corrected = { name: result.name, can_release: true, grand_total: 150 };
 const restricted = { name: result.name, can_release: false, reason: "无权读取放行所需的订单字段。" };
 const blocked = { name: result.name, can_release: false, reason: "请联系集成管理员核对 CRM/MES 状态和订单撤回资格。" };
 for (const [row, label] of [
  [corrected, "待人工确认允许生产"],
  [{...corrected, sync_status: "Failed", sync_error: { code: result.reason_code, message: "上次放行因订单金额为零被拦截。" }}, "待人工确认允许生产"],
  [restricted, restricted.reason],
  [blocked, blocked.reason],
 ]) {
  finance.reconcileResults([result], [row]);
  assert.equal(finance.stateLabel(row), label);
 }
 assert.deepEqual(finance.retryNames([result]), [result.name]);
});

test("the drawer shows the ERP rounded amount and exact field precision", () => {
 const row = { name: "SO-1", currency: "MXN" };
 assert.match(finance.rowsHTML([{...row, grand_total: 0.004, grand_total_at_precision: 0.004, grand_total_precision: 3}]), /0\.004 MXN/);
 const zero = finance.rowsHTML([{...row, grand_total: 0.005, grand_total_at_precision: 0, grand_total_precision: 2}]);
 assert.match(zero, /0\.00 MXN/);
 assert.doesNotMatch(zero, /0\.01 MXN/);
 assert.match(finance.rowsHTML([{...row, grand_total: 10, grand_total_at_precision: 10, grand_total_precision: 0}]), />10 MXN</);
 assert.match(finance.rowsHTML([row]), /<td>—<\/td>/);
});
test("partial batches retry only failed orders, never pending or uncertain responses",()=>{
 assert.deepEqual(finance.retryNames([{name:"A",state:"processing"},{name:"B",state:"failed"},{name:"C",state:"unknown"}]),["B"]);
});
test("processing and successful synchronization have distinct labels",()=>{
 assert.match(finance.stateLabel({process_status:"Deposit Confirmation Processing"}),/处理中/);
 assert.match(finance.stateLabel({process_status:"Pending Production"}),/已完成/);
 assert.equal(finance.stateLabel({process_status:"Rejected",last_confirmation:{status:"Failed"}}),"Rejected");
});
test("each receipt shows its own allocation and account currency, including drafts and cancellations",()=>{
 const html=finance.rowsHTML([{name:"SO-1",can_release:true,receipts:[{name:"PE-1",docstatus:0,payment_type:"Receive",allocated_amount:12,currency:"MXN"},{name:"PE-2",docstatus:2,payment_type:"Receive",allocated_amount:1,currency:"USD"}]}]);
 assert.match(html,/12\.00 MXN/); assert.match(html,/1\.00 USD/); assert.match(html,/草稿/); assert.match(html,/已取消/);
});
test("malicious source names cannot inject markup into financial records",()=>{
 const html=finance.rowsHTML([{name:'<script>x</script>',reason:'<img onerror=x>',can_release:false,can_reject:true}]);
 assert.ok(!html.includes('<script>')); assert.match(html,/&lt;img/);
 assert.match(html,/data-name="&lt;script&gt;x&lt;\/script&gt;"/);
});
test("reject is shown per order only when the server grants that action",()=>{
 const eligible=finance.rowsHTML([{name:"SO-1",can_reject:true}]);
 const blocked=finance.rowsHTML([{name:"SO-2",can_reject:false}]);
 assert.match(eligible,/crm-release-reject/);
 assert.match(eligible,/>驳回<\/button>/);
 assert.match(eligible,/data-name="SO-1"/);
 assert.ok(!blocked.includes("crm-release-reject"));
});
test("button wording identifies production and displays the selected count",()=>{
 assert.equal(finance.buttonLabel(1),"允许生产（1单）"); assert.equal(finance.buttonLabel(5),"允许生产（5单）");
});

test("current synchronized status wins over an older failed attempt",()=>{
 assert.match(finance.stateLabel({process_status:"Pending Production",last_confirmation:{status:"Failed"}}),/已完成/);
});

test("failed MES response shows the safe summary and escapes it in the review drawer",()=>{
 const row={name:"SO-1",process_status:"Pending Deposit Confirmation",last_confirmation:{status:"Failed"},sync_error:{code:"ERP_SALES_ORDER_IDENTITY_CONFLICT",message:"MES 订单映射冲突，请核对 ERP/CRM 单号与 MES 既有映射，处理冲突后重试。"}};
 assert.match(finance.stateLabel(row),/订单映射冲突/);
 assert.match(finance.rowsHTML([{...row,sync_error:{message:"<script>x</script>"}}]),/&lt;script&gt;x&lt;\/script&gt;/);
});

test("release operator without log read permission sees failure and can retry",()=>{
 const row={name:"SO-1",process_status:"Pending Deposit Confirmation",can_release:true,last_confirmation:null,sync_status:"Failed",sync_error:null};
 assert.equal(finance.failedReview(row),true);
 assert.match(finance.stateLabel(row),/同步失败/);
 const results=[{name:row.name,state:"processing"}];
 finance.reconcileResults(results,[row]);
 assert.deepEqual(finance.retryNames(results),["SO-1"]);
 assert.equal(finance.failedReview({...row,state:undefined,process_status:"Deposit Confirmation Processing",sync_status:"Pending"}),false);
 const stillProcessing={name:"SO-2",process_status:"Deposit Confirmation Processing",sync_status:"Failed"};
 const inFlight=[{name:"SO-2",state:"processing"}];
 finance.reconcileResults(inFlight,[stillProcessing]);
 assert.equal(inFlight[0].state,"processing");
});

test("direct product release shows financial approval and preserves final payment guidance",()=>{
 const row={name:"NSF-SO",fulfillment_route:"DIRECT",process_status:"Pending Final Payment"};
 assert.equal(finance.stateLabel(row),"已完成财务放行（无需 MES 生产）");
 assert.match(finance.rowsHTML([row]),/仍需核销尾款后发货/);
 assert.match(finance.stateLabel({...row,fulfillment_route:undefined}),/已完成生产放行同步/);
});

test("unknown historical route is shown as requiring verification instead of successful release",()=>{
 const row={name:"OLD-SO",fulfillment_route:"UNKNOWN",process_status:"Pending Final Payment"};
 assert.match(finance.stateLabel(row),/Historical order fulfillment route is unknown/);
 assert.ok(!finance.stateLabel(row).includes("已完成"));
});
