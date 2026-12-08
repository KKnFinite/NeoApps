const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("app/static/js/neorain_planner.js", "utf8");

function fixture(response) {
    const button = {setAttribute(name, value) { this[name] = value; }};
    const feedback = {hidden:true};
    const form = {dataset:{}, isConnected:true, elements:{fuel_revision:{value:"old"}, acknowledged:{value:"true"}},
        querySelector:s=>s==="button" ? button : feedback, closest:()=>({cells:[]})};
    const notice = {hidden:true};
    const content = {cleared:false, replaceChildren() { this.cleared = true; form.isConnected = false; }};
    const root = {querySelector:s=>s.includes("refresh-status") ? notice : content,
        addEventListener(_name, listener) { this.submit = listener; },dispatchEvent() {}};
    let posts = 0;
    vm.runInNewContext(source, {window:{NeoFormFeedback:{status(node,text,state=''){
        Object.assign(node,{textContent:text,hidden:!text,state});
    }}},document:{querySelector:()=>root}, Event, FormData:class {},
        fetch:async()=>{ posts++; return response; }});
    const submit = () => root.submit({target:{closest:()=>form},preventDefault(){}});
    return {submit, button, form, feedback, notice, content, count:()=>posts};
}

test("one click uses the confirmed receipt for the next toggle", async () => {
    const f = fixture({ok:true,status:200,json:async()=>({ok:true,fuel_revision:"new",acknowledged:true})});
    await Promise.all([f.submit(), f.submit()]);
    assert.equal(f.count(),1);
    assert.equal(f.form.elements.fuel_revision.value,"new");
    assert.equal(f.form.elements.acknowledged.value,"false");
    assert.equal(f.button["aria-pressed"],"true");
    assert.equal(f.feedback.hidden,true);
    assert.equal(f.feedback.textContent,"");
});

test("a stale receipt is never confirmed and a revoked workspace clears immediately", async () => {
    for (const code of [403,409]) {
        const f = fixture({ok:false,status:code});
        await f.submit();
        assert.equal(f.count(),1);
        assert.equal((code===403 ? f.notice : f.feedback).state,"error");
        assert.equal(f.content.cleared,code===403);
        assert.equal(f.form.elements.fuel_revision.value,"old");
    }
});
