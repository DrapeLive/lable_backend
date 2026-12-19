$ErrorActionPreference = 'Stop'
$endpoint = 'http://127.0.0.1:9000'
$guid = '0d8bda67-9326-4c3a-8ce4-8c60862bbd4a'

function Export-Collection($id, $kind, $methods, $company = '') {
    $native = ($methods | ForEach-Object { "<NATIVEMETHOD>$_</NATIVEMETHOD>" }) -join ''
    $current = if ($company) { "<SVCURRENTCOMPANY>$company</SVCURRENTCOMPANY>" } else { '' }
    $request = "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>$id</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>`$`$SysName:XML</SVEXPORTFORMAT>$current</STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME=`"$id`" ISMODIFY=`"No`"><TYPE>$kind</TYPE>$native</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    $response = Invoke-WebRequest -UseBasicParsing -Uri $endpoint -Method Post -ContentType 'application/xml' -Body $request -TimeoutSec 60
    return [xml]$response.Content.Replace('&#4;', ' ')
}

$companies = Export-Collection 'StockFlowCompanies' 'Company' @('Name', 'GUID', 'GSTIN', 'CMPGSTIN', 'GSTREGISTRATION.LIST')
$verified = @($companies.SelectNodes('//COMPANY[NAME and GUID]') | Where-Object {
    $_.SelectSingleNode('NAME').InnerText -eq 'Stock_flow' -and $_.SelectSingleNode('GUID').InnerText -eq $guid
})
if ($verified.Count -ne 1) { throw 'Local Tally company name/GUID verification failed; no further export.' }
Write-Output "Verified local company GUID: $guid"
$companyNode = $verified[0]
foreach ($node in $companyNode.SelectNodes('.//*[contains(local-name(), "GSTIN")]')) {
    $value = $node.InnerText.Trim()
    if ($value -and $value -ne 'Not Found') {
        Write-Output "Company $($node.LocalName): length=$($value.Length) prefix=$($value.Substring(0, [Math]::Min(2, $value.Length)))"
    }
}

$odbc = [System.Data.Odbc.OdbcConnection]::new('DSN=TallyODBC64_9000')
try {
    $odbc.Open()
    foreach ($field in @('$GSTIN', '$GSTREGNUMBER', '$GSTREGISTRATIONNUMBER', '$CMPGSTIN')) {
        try {
            $query = $odbc.CreateCommand()
            $query.CommandText = 'SELECT $Name, ' + $field + ' FROM Company'
            $rows = $query.ExecuteReader()
            while ($rows.Read()) {
                if ($rows.GetValue(0).ToString() -ne 'Stock_flow') { continue }
                $value = $rows.GetValue(1).ToString().Trim()
                Write-Output "ODBC company $($field): $(if ($value -and $value -ne 'Not Found') { 'present, length=' + $value.Length + ', state=' + $value.Substring(0, [Math]::Min(2, $value.Length)) } else { 'not returned' })"
            }
            $rows.Close()
        } catch {
            Write-Output "ODBC company $($field): unavailable ($($_.Exception.GetType().Name))"
        }
    }
} catch {
    Write-Output "ODBC company GSTIN: query unavailable ($($_.Exception.GetType().Name))"
} finally {
    $odbc.Close()
}

$types = Export-Collection 'StockFlowVoucherTypesR12G' 'VoucherType' @('Name', 'GUID', 'NUMBERINGMETHOD', 'NUMBERINGSTYLE', 'ISINVENTORYVOUCHER', 'AFFECTSSTOCK', 'ISINVOICE') 'Stock_flow'
$sales = @($types.SelectNodes('//VOUCHERTYPE') | Where-Object { $_.GetAttribute('NAME') -eq 'Gst Sale' })
if ($sales.Count -ne 1) { throw "Expected one Gst Sale voucher type, got $($sales.Count)" }
foreach ($tag in @('GUID', 'NUMBERINGMETHOD', 'NUMBERINGSTYLE', 'ISINVENTORYVOUCHER', 'AFFECTSSTOCK', 'ISINVOICE')) {
    $node = $sales[0].SelectSingleNode($tag)
    Write-Output "Gst Sale $tag=$($node.InnerText)"
}

$items = Export-Collection 'StockFlowStockItemsR12G' 'StockItem' @('Name', 'GUID', 'GSTHSNCODE', 'BASEUNITS', 'OPENINGBALANCE', 'CLOSINGBALANCE') 'Stock_flow'
$junior = @($items.SelectNodes('//STOCKITEM') | Where-Object { $_.GetAttribute('NAME') -eq 'Juniour Shirt' })
if ($junior.Count -ne 1) { throw "Expected one Juniour Shirt stock item, got $($junior.Count)" }
foreach ($tag in @('GSTHSNCODE', 'BASEUNITS', 'OPENINGBALANCE', 'CLOSINGBALANCE')) {
    $node = $junior[0].SelectSingleNode($tag)
    Write-Output "Juniour Shirt $tag=$($node.InnerText)"
}

$vouchers = Export-Collection 'StockFlowVouchersR12G' 'Voucher' @('DATE', 'VOUCHERTYPENAME', 'VOUCHERNUMBER', 'NUMBERINGSTYLE', 'AFFECTSSTOCK', 'CMPGSTIN', 'ISOPTIONAL', 'ALLINVENTORYENTRIES.LIST') 'Stock_flow'
$matches = @($vouchers.SelectNodes('//VOUCHER') | Where-Object { $_.SelectSingleNode('VOUCHERTYPENAME').InnerText -eq 'Gst Sale' })
Write-Output "Gst Sale vouchers exported: $($matches.Count)"
foreach ($voucher in $matches | Select-Object -First 3) {
    $fields = @('DATE', 'VOUCHERNUMBER', 'NUMBERINGSTYLE', 'AFFECTSSTOCK') | ForEach-Object {
        "$($_)=$($voucher.SelectSingleNode($_).InnerText)"
    }
    $lines = @($voucher.SelectNodes('ALLINVENTORYENTRIES.LIST'))
    $voucherGstin = $voucher.SelectSingleNode('CMPGSTIN').InnerText.Trim()
    Write-Output "Gst Sale voucher: $($fields -join ' ') inventory_lines=$($lines.Count) historical_company_gstin=$(if ($voucherGstin -and $voucherGstin -ne 'Not Found') { 'present, length=' + $voucherGstin.Length + ', state=' + $voucherGstin.Substring(0, [Math]::Min(2, $voucherGstin.Length)) } else { 'not returned' })"
}
$withJunior = @($vouchers.SelectNodes('//VOUCHER') | Where-Object {
    @($_.SelectNodes('ALLINVENTORYENTRIES.LIST/STOCKITEMNAME') | Where-Object { $_.InnerText -eq 'Juniour Shirt' }).Count -gt 0
})
Write-Output "All exported vouchers containing Juniour Shirt: $($withJunior.Count)"
foreach ($voucher in $withJunior | Select-Object -First 5) {
    $quantities = @($voucher.SelectNodes('ALLINVENTORYENTRIES.LIST') | Where-Object {
        $_.SelectSingleNode('STOCKITEMNAME').InnerText -eq 'Juniour Shirt'
    } | ForEach-Object { $_.SelectSingleNode('BILLEDQTY').InnerText.Trim() })
    Write-Output "Voucher type=$($voucher.SelectSingleNode('VOUCHERTYPENAME').InnerText) Juniour Shirt billed=$($quantities -join ', ')"
}
