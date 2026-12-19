$ErrorActionPreference = 'Stop'
$url = 'http://127.0.0.1:9000'
$company = 'Stock_flow'
$guid = '0d8bda67-9326-4c3a-8ce4-8c60862bbd4a'

function Export-Collection($id, $type, $methods, $companyName = '') {
    $native = ($methods | ForEach-Object { "<NATIVEMETHOD>$_</NATIVEMETHOD>" }) -join ''
    $current = if ($companyName) { "<SVCURRENTCOMPANY>$companyName</SVCURRENTCOMPANY>" } else { '' }
    $body = "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>$id</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>`$`$SysName:XML</SVEXPORTFORMAT>$current</STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME=`"$id`" ISMODIFY=`"No`"><TYPE>$type</TYPE>$native</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    $response = Invoke-WebRequest -UseBasicParsing -Uri $url -Method Post -ContentType 'application/xml' -Body $body -TimeoutSec 60
    return [xml]$response.Content.Replace('&#4;', ' ')
}

$companies = Export-Collection 'StockFlowCompanies' 'Company' @('Name', 'GUID')
$verified = @($companies.SelectNodes('//COMPANY[NAME and GUID]') | Where-Object {
    $_.SelectSingleNode('NAME').InnerText -eq $company -and $_.SelectSingleNode('GUID').InnerText -eq $guid
})
if ($verified.Count -ne 1) {
    $found = @($companies.SelectNodes('//COMPANY[NAME and GUID]') | ForEach-Object {
        "$($_.SelectSingleNode('NAME').InnerText) ($($_.SelectSingleNode('GUID').InnerText))"
    }) -join ', '
    throw "Local Tally company GUID/name did not match the authorized Stock_flow company. Found: $found"
}
Write-Output "Verified company: $company ($guid)"

$fields = @('Name', 'GUID', 'ALTERID', 'BASEUNITS', 'PARENT', 'GSTHSNCODE', 'GSTHSNNAME', 'GSTCLASSIFICATION', 'GSTDETAILS.LIST', 'OPENINGBALANCE', 'CLOSINGBALANCE')
foreach ($spec in @(@('StockFlowStockItems', 'StockItem', 'STOCKITEM'), @('StockFlowStockItemsHsn', 'StockItem', 'STOCKITEM'), @('StockFlowStockGroupsHsn', 'Stock Group', 'STOCKGROUP'))) {
    $methods = if ($spec[0] -eq 'StockFlowStockItems') { $fields } else { $fields + @('ALLGSTDETAILS.LIST', 'HSNDETAILS.LIST') }
    $doc = Export-Collection $spec[0] $spec[1] $methods $company
    if ($spec[2] -eq 'STOCKITEM') {
        $nodes = @($doc.SelectNodes('//STOCKITEM') | Where-Object { $_.GetAttribute('NAME') -eq 'Juniour Shirt' })
    } else { $nodes = @($doc.SelectNodes('//STOCKGROUP')) }
    foreach ($node in $nodes) {
        $name = if ($node.GetAttribute('NAME')) { $node.GetAttribute('NAME') } else { $node.SelectSingleNode('NAME').InnerText }
        $values = @($node.SelectNodes('.//*[contains(local-name(), "HSN")]') | ForEach-Object { "$( $_.LocalName )=$( $_.InnerText.Trim() )" })
        $parent = $node.SelectSingleNode('PARENT')
        Write-Output "$($spec[0]) name=$name parent=$($parent.InnerText) HSN=$($values -join '; ')"
    }
    if ($spec[2] -eq 'STOCKITEM' -and $nodes.Count -ne 1) { throw "Expected exactly one Juniour Shirt; got $($nodes.Count)." }
}
