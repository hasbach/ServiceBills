import {
    validateItem, validateManualText, insertAt, insertVariable, removeVariableBefore, hasBrokenVariable, toLabels, toKeys,
    countPlaceholders,
} from './standardTemplateValidation';

const base = {
    key: 'payment_paid',
    name: 'payment_confirmation_v2',
    header: '',
    body: 'Dear {customer_name}, we received {amount}. Balance: {balance}.',
    footer: '',
    buttons: [],
    use_existing: false,
    existing: null,
    variables: [{ key: 'customer_name' }, { key: 'amount' }, { key: 'balance' }],
};

test('valid catalog text passes', () => {
    expect(validateItem(base).errors).toEqual([]);
});

test('missing variable is named', () => {
    const r = validateItem({ ...base, body: 'Dear {customer_name}, we received {amount}. Thanks.' });
    expect(r.errors).toContain('Missing variable {balance}');
});

test('unknown and duplicate variables are named', () => {
    const r = validateItem({ ...base, body: 'Hi {customer_name} {amount} {balance} {balance} {foo} {Bar}.' });
    expect(r.errors).toEqual(expect.arrayContaining([
        'Variable {balance} must appear exactly once (found 2)',
        'Unknown variable {foo}: this template can only use {customer_name}, {amount}, {balance}',
        'Unknown variable {Bar}',
    ]));
});

test('variables may move unless the order is fixed', () => {
    const moved = { ...base, body: 'Balance {balance}, paid {amount}, thanks {customer_name}!' };
    expect(validateItem(moved).errors).toEqual([]);
    expect(validateItem({ ...moved, fixed_order: true }).errors[0]).toMatch(/must stay in this order/);
});

test('body may not start or end with a variable', () => {
    const r = validateItem({ ...base, body: '{customer_name} paid {amount}, balance {balance}' });
    expect(r.errors).toContain('Body must not start with a variable. Add some words before it');
    expect(r.errors).toContain('Body must not end with a variable. Add some words or punctuation after it');
});

test('length limits and no variables outside the body', () => {
    const r = validateItem({ ...base, header: 'x'.repeat(61), footer: 'Hi {amount}', body: base.body + 'y'.repeat(1024) });
    expect(r.errors).toContain('Header is longer than 60 characters');
    expect(r.errors).toContain('Footer cannot contain a variable');
    expect(r.errors).toContain('Body is longer than 1024 characters');
});

test('button text is required and limited', () => {
    const item = { ...base, variables: [], body: 'Pay your bill online now.', buttons: [{ type: 'URL', text: '' }] };
    expect(validateItem(item).errors).toContain('Button 1 text is required');
    expect(validateItem({ ...item, buttons: [{ type: 'URL', text: 'Pay now' }] }).errors).toEqual([]);
});

test('use existing skips text checks', () => {
    expect(validateItem({ ...base, body: '', use_existing: true, existing: { status: 'APPROVED' } }).errors).toEqual([]);
});

test('same name as existing without use-existing is blocked', () => {
    const r = validateItem({ ...base, existing: { status: 'REJECTED' }, existingName: 'payment_confirmation_v2' });
    expect(r.errors[0]).toMatch(/already exists/);
});

test('meta numeric placeholders are rejected', () => {
    expect(validateItem({ ...base, body: base.body + ' Ref {{1}}.' }).errors)
        .toContain('Use "Insert variable" instead of {{1}}-style numbers');
    expect(countPlaceholders('a {amount} b {amount}')).toEqual({ amount: 2 });
});

test('insertAt puts the placeholder at the caret', () => {
    expect(insertAt('Hello world', 6, 6, 'customer_name')).toEqual({ text: 'Hello {customer_name}world', caret: 21 });
    expect(insertAt('Hi', undefined, undefined, 'amount').text).toBe('Hi{amount}');
});

test('variables side by side need words between them', () => {
    expect(validateItem({ ...base, body: 'Hi {customer_name} {amount}, {balance}.' }).errors)
        .toEqual(['Put some words between {customer_name} and {amount}']);
});

test('a business detail that is not filled in is refused', () => {
    const variables = [{ key: 'business_email', label: 'Business email', required: false, available: false, group: 'business' }];
    const wanted = '{business_email} is empty in your Business Details. Fill it in there first';
    expect(validateManualText('Mail {business_email}.', variables).errors).toEqual([wanted]);
    expect(validateItem({ ...base, body: `${base.body} Mail {business_email}.`, variables: [...base.variables, ...variables] }).errors).toEqual([wanted]);
});

test('variables read by name and are stored by key', () => {
    const variables = [{ key: 'customer_name', label: 'Customer name' }];
    expect(toLabels('Hi {customer_name}, {foo}', variables)).toBe('Hi {Customer name}, {foo}');
    expect(toKeys('Hi { customer NAME}, {customer_name}, {Foo}', variables)).toBe('Hi {customer_name}, {customer_name}, {Foo}');
});

test('insertVariable keeps a space around words, not after a currency sign', () => {
    expect(insertVariable('Thank you!', 10, 10, 'Plan')).toEqual({ text: 'Thank you! {Plan}', caret: 17 });
    expect(insertVariable('Pay $ now', 5, 5, 'Amount').text).toBe('Pay ${Amount} now');
    expect(insertVariable('Hello world', 6, 6, 'Plan')).toEqual({ text: 'Hello {Plan} world', caret: 12 });
    expect(insertVariable('شكرا', undefined, undefined, 'Plan').text).toBe('شكرا {Plan}');
});

test('a half-deleted variable is noticed', () => {
    expect(removeVariableBefore('Hi {Plan} ok', 9)).toEqual({ text: 'Hi  ok', caret: 3 });
    expect(removeVariableBefore('Hi {Plan} ok', 10)).toBeNull();
    expect(hasBrokenVariable('Hi {Plan ok')).toBe(true);
    expect(hasBrokenVariable('Hi {Plan} ok')).toBe(false);
});
