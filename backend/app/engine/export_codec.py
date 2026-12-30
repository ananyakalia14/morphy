"""Bounded exports of the worker's authenticated JSON result envelope."""
import csv
import io
import json
import math


MAX_BYTES = 10 * 1024 * 1024
MAX_ROWS = 1000
MAX_COLUMNS = 256


class ExportError(ValueError):
    pass


def decode_result(payload):
    if len(payload)>MAX_BYTES:
        raise ExportError("Result too large")
    try:
        record=json.loads(payload)
        columns=record["columns"]
        rows=record["rows"]
        if (not isinstance(columns,list) or not 1<=len(columns)<=MAX_COLUMNS
            or not all(isinstance(c,str) and 1<=len(c)<=1024 for c in columns)

            or not isinstance(rows,list) or len(rows)>MAX_ROWS
            or type(record["row_count"]) is not int or record["row_count"]!=len(rows)):
            raise ExportError("Invalid result shape")
        for row in rows:
            if not isinstance(row,list) or len(row)!=len(columns):
                raise ExportError("Invalid result shape")
            for value in row:
                if value is not None and type(value) not in (str,bool,int,float):
                    raise ExportError("Invalid cell")
                if isinstance(value,float) and not math.isfinite(value):
                    raise ExportError("Non-finite cell")
        return columns,rows
    except (ValueError,KeyError,TypeError,UnicodeDecodeError,RecursionError,OverflowError) as error:
        raise ExportError("Invalid result envelope") from None


def safe_csv_cell(value):
    if not isinstance(value,str):
        return value
    # Spreadsheet formula safety: leading whitespace/control chars can obscure
    # formula prefixes. Apply to both headers and data; numeric JSON cells stay numeric.
    pos=0
    while pos<len(value) and (value[pos].isspace() or ord(value[pos])<32 or value[pos]=="\ufeff"):
        pos+=1
    probe=value[pos:pos+1]
    if (value and ord(value[0])<32) or (probe and probe[0] in "=+-@"):
        return "'"+value
    return value


class BoundedText(io.StringIO):
    def __init__(self):
        super().__init__(newline="")
        self.size=0
    def write(self,s):
        self.size+=len(s.encode("utf-8"))
        if self.size>MAX_BYTES:
            raise ExportError("Export exceeds limit")
        return super().write(s)


def csv_bytes(columns,rows):
    stream=BoundedText()
    writer=csv.writer(stream,lineterminator="\r\n")
    writer.writerow([safe_csv_cell(c) for c in columns])
    for row in rows:
        writer.writerow([safe_csv_cell(v) for v in row])
    return stream.getvalue().encode("utf-8")


def parquet_bytes(columns,rows):
    if len(set(columns))!=len(columns):
        raise ExportError("Parquet requires unique column names")
    import pyarrow as pa
    import pyarrow.parquet as pq
    # Preserve homogeneous JSON primitive types, including nulls. Mixed types
    # become canonical JSON scalar strings rather than guessing numeric types.
    arrays=[]
    for i in range(len(columns)):
        values=[row[i] for row in rows]
        kinds={type(v) for v in values if v is not None}
        if len(kinds)>1:
            values=[None if v is None else json.dumps(v,ensure_ascii=False) for v in values]
        try:
            arrays.append(pa.array(values))
        except (ValueError,OverflowError,pa.ArrowException):
            raise ExportError("Unsupported Parquet value") from None
    table=pa.Table.from_arrays(arrays,names=columns)
    sink=pa.BufferOutputStream()
    pq.write_table(table,sink,compression="snappy",row_group_size=1000)
    data=sink.getvalue()
    if data.size>MAX_BYTES:
        raise ExportError("Export exceeds limit")
    return data.to_pybytes()


def convert(payload,format):
    columns,rows=decode_result(payload)
    if format=="csv":
        return csv_bytes(columns,rows)
    if format=="parquet":
        return parquet_bytes(columns,rows)
    raise ExportError("Unsupported format")


