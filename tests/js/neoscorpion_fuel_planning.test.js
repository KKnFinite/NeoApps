const test = require("node:test");
const assert = require("node:assert/strict");

const {
    calculateApuAllowance, displayFuel, finalNeo,
    planFuelByTank,
    remainingReadingsComplete,
} = require("../../app/static/js/neoscorpion_fuel_planning.js");


test("immediate planner reacts to center Remaining and APU source", () => {
    const centerSource = planFuelByTank({
        aircraftType: "B757",
        required: 50,
        remaining: {ctr: 5},
        actual: {},
        apuRunning: true,
        apuAllowance: 0.5,
        apuSource: "ctr",
    });
    const leftSource = planFuelByTank({
        aircraftType: "B757",
        required: 50,
        remaining: {ctr: 5},
        actual: {},
        apuRunning: true,
        apuAllowance: 0.5,
        apuSource: "left",
    });

    assert.deepEqual(
        Object.fromEntries(
            Object.entries(centerSource).map(([code, value]) => [code, value.toFixed(1)])
        ),
        {left: "14.6", ctr: "21.3", right: "14.6"}
    );
    assert.deepEqual(
        Object.fromEntries(
            Object.entries(leftSource).map(([code, value]) => [code, value.toFixed(1)])
        ),
        {left: "15.1", ctr: "20.8", right: "14.6"}
    );
    assert.equal(
        Object.values(centerSource).reduce((sum, value) => sum + value, 0).toFixed(1),
        "50.5"
    );
});


test("preview APU allowance uses the server rounding rule", () => {
    const plannedDepartureUtc = "2026-08-18T05:00:00Z";
    const examples = [
        [Date.parse("2026-08-18T03:45:00Z"), 0.4],
        [Date.parse("2026-08-18T03:30:00Z"), 0.45],
        [Date.parse("2026-08-18T02:30:00Z"), 0.75],
    ];
    for (const [confirmedAtMs, expected] of examples) {
        assert.equal(
            calculateApuAllowance({
                plannedDepartureUtc,
                windowMinutes: 0,
                confirmedAtMs,
                rate: 0.30,
            }),
            expected
        );
    }
});


test("unconfirmed or missing APU source keeps planned values incomplete", () => {
    assert.equal(planFuelByTank({
        aircraftType: "B757",
        required: 50,
        remaining: {},
        actual: {},
        apuRunning: null,
        apuAllowance: null,
        apuSource: "",
    }), null);
    assert.equal(planFuelByTank({
        aircraftType: "B757",
        required: 50,
        remaining: {},
        actual: {},
        apuRunning: true,
        apuAllowance: 0.4,
        apuSource: "",
    }), null);
});


test("747 preview uses current Actual dependencies", () => {
    const plan = planFuelByTank({
        aircraftType: "B747-8",
        required: 180,
        remaining: {},
        actual: {main_l_out: 20, main_l_in: 50},
        apuRunning: false,
        apuAllowance: 0,
        apuSource: "",
    });

    assert.equal(plan.main_l_out, 20);
    assert.equal(plan.main_l_in, 50);
    assert.equal(plan.center_wing, 19.4);
});


test("planned preview waits for every Remaining reading and accepts explicit zero", () => {
    const tanks = ["left", "ctr", "right"];
    const remaining = {left: 0, ctr: null, right: 10};
    assert.equal(remainingReadingsComplete(tanks, remaining), false);
    remaining.ctr = 0;
    assert.equal(remainingReadingsComplete(tanks, remaining), true);
    const plan = planFuelByTank({
        aircraftType: "B757",
        required: 20,
        remaining,
        actual: {},
        apuRunning: false,
        apuAllowance: 0,
        apuSource: "",
    });
    assert.equal(plan.left, 10);
    assert.equal(plan.right, 10);
});

test("physical measurements keep hundredths and only the final net floors", () => {
    for (const [gross, allowance, net] of [[12.34+12.34,.6,24], [34.3,.3,34],
        [34.35,.4,33.9], [25.25,.4,24.8], [12.39,.3,12], [12.4,.3,12.1], [12.41,.3,12.1]]) {
        assert.equal(finalNeo(gross, allowance), net);
    }
    assert.deepEqual([12.15,12.34,6.05,24.68].map(displayFuel), ["12.15","12.34","6.05","24.68"]);
});

test("standard and uplift ceilings stay independent across midnight", () => {
    const departure = "2026-12-20T00:01:00Z";
    for (const [millis, standard, uplift] of [[599999,.05,.1],[600000,.05,.1],[600001,.1,.1],
        [1199999,.1,.1],[1200000,.1,.1],[1200001,.15,.2],[4200000,.35,.4]]) {
        const input = {plannedDepartureUtc:departure, windowMinutes:0,
            confirmedAtMs:Date.parse(departure)-millis, rate:.3};
        assert.equal(calculateApuAllowance(input), standard);
        assert.equal(calculateApuAllowance({...input, uplift:true}), uplift);
    }
});

test("the limit applies to the complete base, before the source allowance", () => {
    const inputs = {
        aircraftType: "B757", required: 21.8,
        remaining: {left: 9.8, ctr: 0.5, right: 10.8},
        apuRunning: true, apuSource: "left", apuAllowance: 0.9,
    };
    assert.deepEqual(planFuelByTank({...inputs, lateralLimitLbs: 300}),
        {left: 11.4, ctr: 0.5, right: 10.8});
    assert.equal(planFuelByTank({...inputs, lateralLimitLbs: 299}), null);
    assert.equal(planFuelByTank({...inputs, lateralLimitLbs: 0}), null);
});

test("both wing offsets can balance before APU even if one alone cannot", () => {
    const plan = planFuelByTank({
        aircraftType: "A300", required: 70, lateralLimitLbs: 0,
        remaining: {ctr: 10, l_in: 22.2, r_in: 22.2},
        apuRunning: true, apuSource: "l_in", apuAllowance: 0.4,
    });
    assert.deepEqual(plan, {l_out: 7.8, l_in: 22.6, ctr: 10, r_in: 22.2, r_out: 7.8, tt: 0});
});

test("APU cannot cover a base below Remaining", () => {
    const inputs = {
        aircraftType: "B757", required: 20, lateralLimitLbs: 500,
        remaining: {left: 10.4, ctr: 0, right: 9.5},
        apuRunning: true, apuSource: "left", apuAllowance: 0.4,
    };
    assert.equal(planFuelByTank(inputs), null);
    assert.deepEqual(planFuelByTank({...inputs, applyFloors: false}),
        {left: 10.4, ctr: 0, right: 10});
});
