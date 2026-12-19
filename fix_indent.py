with open('apps/tally/tests.py', 'rb') as f:
    content = f.read()

old = b')\ntax_ledger = TallyLedger.objects.create('
new = b')\n        tax_ledger = TallyLedger.objects.create('
result = content.replace(old, new)
if result != content:
    print('Replaced with LF!')
    content = result
else:
    print('Not found with LF, trying CRLF')
    old2 = b')\rntax_ledger = TallyLedger.objects.create('
    new2 = b')\rn        tax_ledger = TallyLedger.objects.create('
    result = content.replace(old2, new2)
    if result != content:
        print('Replaced with CRLF!')
        content = result
    else:
        print('Still not found')

with open('apps/tally/tests.py', 'wb') as f:
    f.write(content)
print('Done')