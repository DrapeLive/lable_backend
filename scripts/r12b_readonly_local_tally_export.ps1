$ErrorActionPreference = 'Stop'
$company = 'Stock_flow'
$url = 'http://127.0.0.1:9000'

function Get-Field($node, $name) {
    $child = $node.SelectSingleNode("./$name")
    if ($child) { return $child.InnerText.Trim() }
    return $node.GetAttribute($name.ToUpperInvariant()).Trim()
}

function Export-Collection($label, $collection, $type, $tag, $methods) {
    $nativeMethods = ($methods | ForEach-Object { "<NATIVEMETHOD>$_</NATIVEMETHOD>" }) -join ''
    $body = @"
<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>$collection</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>`$`$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>$company</SVCURRENTCOMPANY></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME="$collection" ISMODIFY="No"><TYPE>$type</TYPE>$nativeMethods</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>
"@
    $response = Invoke-WebRequest -UseBasicParsing -Uri $url -Method Post -ContentType 'application/xml' -Body $body -TimeoutSec 20
    Write-Output "Export $label HTTP $([int]$response.StatusCode)"
    [xml]$xml = $response.Content
    $rows = @($xml.SelectNodes("//$tag") | Where-Object { Get-Field $_ 'NAME' })
    Write-Output "$label`: $($rows.Count) records"
    if ($label -eq 'Voucher' -and $rows.Count -eq 0) {
        $headLength = [Math]::Min(1200, $response.Content.Length)
        Write-Output "Voucher export response: $($response.Content.Substring(0, $headLength))"
    }
    if ($label -eq 'Ledger') {
        $selected = $rows | Where-Object {
            $text = "$(Get-Field $_ 'NAME') $(Get-Field $_ 'PARENT') $(Get-Field $_ 'GROUP')".ToUpperInvariant()
            $text -match 'SALES|INCOME|DUTIES|TAX|SUNDRY DEBTORS'
        }
        foreach ($row in $selected | Select-Object -First 50) {
            [pscustomobject]@{
                name = Get-Field $row 'NAME'
                guid = Get-Field $row 'GUID'
                parent = Get-Field $row 'PARENT'
                group = Get-Field $row 'GROUP'
                gstin_present = [bool](Get-Field $row 'GSTIN')
                gst_registration_type = Get-Field $row 'GSTREGISTRATIONTYPE'
            } | ConvertTo-Json -Compress
        }
    } elseif ($label -eq 'Stock Item') {
        $invalidHsn = @($rows | Where-Object { (Get-Field $_ 'GSTHSNCODE') -notmatch '^\d{4,8}$' }).Count
        $invalidUnit = @($rows | Where-Object { (Get-Field $_ 'BASEUNITS') -match 'Not Found|Not Applicable|^$' }).Count
        Write-Output "Invalid/missing HSN: $invalidHsn; invalid/missing unit: $invalidUnit"
        foreach ($row in $rows | Select-Object -First 30) {
            [pscustomobject]@{
                name = Get-Field $row 'NAME'
                hsn = Get-Field $row 'GSTHSNCODE'
                unit = Get-Field $row 'BASEUNITS'
                opening = Get-Field $row 'OPENINGBALANCE'
                closing = Get-Field $row 'CLOSINGBALANCE'
                opening_value = Get-Field $row 'OPENINGVALUE'
                closing_value = Get-Field $row 'CLOSINGVALUE'
            } | ConvertTo-Json -Compress
            if ((Get-Field $row 'NAME') -eq 'Juniour Shirt') {
                Write-Output 'Raw Junior Shirt STOCKITEM XML:'
                Write-Output $row.OuterXml
            }
        }
    } elseif ($label -eq 'Stock Group') {
        foreach ($row in $rows) {
            [pscustomobject]@{
                name = Get-Field $row 'NAME'
                guid = Get-Field $row 'GUID'
                parent = Get-Field $row 'PARENT'
                hsn = Get-Field $row 'GSTHSNCODE'
                gst_classification = Get-Field $row 'GSTCLASSIFICATION'
                raw_xml = $row.OuterXml
            } | ConvertTo-Json -Compress
        }
    } elseif ($label -eq 'Company') {
        foreach ($row in $rows) {
            [pscustomobject]@{
                name = Get-Field $row 'NAME'
                guid = Get-Field $row 'GUID'
                state = Get-Field $row 'STATE'
                country = Get-Field $row 'COUNTRY'
                gstin_present = [bool](Get-Field $row 'GSTIN')
                gst_registration_type = Get-Field $row 'GSTREGISTRATIONTYPE'
                gst_applicable = Get-Field $row 'ISGSTAPPLICABLE'
            } | ConvertTo-Json -Compress
        }
    } elseif ($label -eq 'Voucher') {
        foreach ($row in $rows) {
            $entries = @($row.SelectNodes('./ALLINVENTORYENTRIES.LIST | ./INVENTORYENTRIES.LIST'))
            $amounts = @($row.SelectNodes('./ALLLEDGERENTRIES.LIST/AMOUNT | ./LEDGERENTRIES.LIST/AMOUNT') | ForEach-Object { $_.InnerText.Trim() })
            [pscustomobject]@{
                guid = Get-Field $row 'GUID'
                master_id = Get-Field $row 'MASTERID'
                voucher_type = Get-Field $row 'VOUCHERTYPENAME'
                voucher_number = Get-Field $row 'VOUCHERNUMBER'
                date = Get-Field $row 'DATE'
                reference = Get-Field $row 'REFERENCE'
                optional = Get-Field $row 'ISOPTIONAL'
                inventory_line_count = $entries.Count
                ledger_amounts = $amounts -join ','
            } | ConvertTo-Json -Compress
        }
    } else {
        foreach ($row in $rows | Select-Object -First 50) {
            [pscustomobject]@{
                name = Get-Field $row 'NAME'
                guid = Get-Field $row 'GUID'
                numbering_method = Get-Field $row 'NUMBERINGMETHOD'
                inventory_capability = Get-Field $row 'ISINVENTORYVOUCHER'
                formal_unit = Get-Field $row 'FORMALNAME'
            } | ConvertTo-Json -Compress
        }
    }
}

Write-Output "Read-only company scope: $company ($url)"
Export-Collection 'Company' 'StockFlowCompanyDetails' 'Company' 'COMPANY' @('Name','GUID','STATE','COUNTRY','GSTIN','GSTREGISTRATIONTYPE','ISGSTAPPLICABLE')
Export-Collection 'Ledger' 'StockFlowLedgers' 'Ledger' 'LEDGER' @('Name','GUID','PARENT','GROUP','GSTIN','GSTREGISTRATIONTYPE')
Export-Collection 'Stock Item' 'StockFlowStockItems' 'StockItem' 'STOCKITEM' @('Name','GUID','ALTERID','BASEUNITS','PARENT','GSTHSNCODE','GSTHSNNAME','GSTCLASSIFICATION','GSTDETAILS.LIST','OPENINGBALANCE','CLOSINGBALANCE','OPENINGVALUE','CLOSINGVALUE')
Export-Collection 'Stock Group' 'StockFlowStockGroups' 'Stock Group' 'STOCKGROUP' @('Name','GUID','Parent','GSTHSNCODE','GSTCLASSIFICATION')
Export-Collection 'Unit' 'StockFlowUnits' 'Unit' 'UNIT' @('Name','FORMALNAME','DECIMALPLACES','GUID')
Export-Collection 'Voucher Type' 'StockFlowVoucherTypes' 'Voucher Type' 'VOUCHERTYPE' @('Name','GUID','NUMBERINGMETHOD','ISINVENTORYVOUCHER')
Export-Collection 'Voucher' 'StockFlowVouchers' 'Voucher' 'VOUCHER' @('Date','GUID','MASTERID','VOUCHERTYPENAME','VOUCHERNUMBER','REFERENCE','ISOPTIONAL','PARTYLEDGERNAME','ALLLEDGERENTRIES','LEDGERENTRIES','ALLINVENTORYENTRIES','INVENTORYENTRIES')
