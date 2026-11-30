import io
import zipfile

from t2.brokers.breeze_master import cash_codes, load_master


def master_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "NSEScripMaster.txt",
            '"Token","ShortName","Series","ExchangeCode"\n'
            '"2885","RELIND","EQ","RELIANCE"\n'
            '"1001","HOMFIR","EQ","HOMEFIRST"\n'
            '"1002","SMALLC","BE","SMALLCO"\n'
            '"1003","XYZBEC","BE","HOMEFIRST"\n'
            '"1004","GSEC","GS","GOI2030"\n',
        )
    return buf.getvalue()


def test_cash_codes_cover_every_cash_stock():
    codes = cash_codes(load_master(master_zip()))
    assert codes == {"RELIANCE": "RELIND", "HOMEFIRST": "HOMFIR", "SMALLCO": "SMALLC"}
