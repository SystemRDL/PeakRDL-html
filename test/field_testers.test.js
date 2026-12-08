// Run with: node --test test/field_testers.test.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(
    path.join(__dirname, "../src/peakrdl_html/static/js/field_testers.js"), "utf8"
);

class ClassList extends Set {
    contains(name) { return this.has(name); }
    remove(name) { this.delete(name); }
}

for(const [range, msb, lsb, encoded] of [
    ["msb0", 4, 11, "0x690"],
    ["lsb0", 11, 4, "0x960"],
]){
    test(range + " field editor", () => {
        const field = {name: "data", msb, lsb, disp: "H"};
        const regInput = {value: encoded, classList: new ClassList()};
        const fieldInput = {dataset: {name: "data"}, classList: new ClassList()};
        const editor = {
            CurrentID: 0,
            RAL: {
                get_node: () => ({fields: [field]}),
                lookup_field_idx: () => 0,
                get_absolute_addr: () => 0n,
            },
            document: {getElementById: id => id === "_RegValueTester" ? regInput : fieldInput},
            userHooks: {onRegValueEditorChange: () => {}, save_extra_reg_state: s => s},
        };
        vm.runInNewContext(script, editor);
        editor.onEncodedRegInput(regInput);
        assert.equal(fieldInput.value, "0x96");

        fieldInput.value = "0x100";
        editor.onDecodedFieldInput(fieldInput);
        assert.ok(fieldInput.classList.contains("invalid"));
        fieldInput.value = "0x12";
        editor.onDecodedFieldInput(fieldInput);
        assert.ok(!fieldInput.classList.contains("invalid"));
        assert.equal(regInput.value, range === "msb0" ? "0x480" : "0x120");
    });
}
