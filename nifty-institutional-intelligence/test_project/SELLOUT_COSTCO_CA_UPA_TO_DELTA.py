# Databricks notebook source
# MAGIC %md
# MAGIC |        |  ![MICHELIN_LOGO](/files/tables/Include/Images/LOGO/LOGO.PNG) |
# MAGIC | ------ | :----------------------------------------------------------: |
# MAGIC | Squad  |                              DRAGONS                            |
# MAGIC | Author |                        Rakes kumar                          |
# MAGIC | Date   |                      20-01-2026                               |
# MAGIC | Sprint |                 184                                        |
# MAGIC | Description | Brings UPA files from SharePoint and performs some formating and column creation and saves to 10_raw with output formated to a delta table. 

# COMMAND ----------

import calendar
import datetime
import pandas as pd
import numpy as np
import os
import json
import re
from datetime import datetime, timedelta
from pyspark.sql.functions import *
from pyspark.sql.types import *
from pyspark.sql.window import Window
from pyspark.sql import functions as F
from pyspark.sql import DataFrame, SparkSession 
from delta.tables import DeltaTable
from datetime import datetime as dt
from pyspark.sql.functions import row_number,regexp_extract, lpad
import datetime as dt
#from pyspark.sql.types import StructType, StructField, StringType, IntegerType, DoubleType, TimestampType
from pyspark.sql.functions import col, format_string, lit, broadcast

# COMMAND ----------

# MAGIC %md
# MAGIC ##FOLDER AND PATH DECLARATION

# COMMAND ----------

env = {
        'GEN2_D3': spark.conf.get('spark.var.adl2.d3'),
        'GEN2_D2': spark.conf.get('spark.var.adl2.d2')
      }

# COMMAND ----------

# DBTITLE 1,Input Path

# Raw 'COSTO_CA' fIle  
COSTCO_CA_UPA_path = f"{env['GEN2_D2']}/10_rawdata_D2/UPA/NA BI Sales and Marketing/Sellout/COSTCO_CA"

#Referentials
CUST_PART_MAP_path = env['GEN2_D3'] + '/30_datamart_D3/UBI/CUST_PART_MAP/CUST_PART_MAP.parquet'
PRODUCT_path        = env['GEN2_D3'] + '/30_datamart_D3/PDN/NACR/PRODUCT'
ST_CUST_path        = env['GEN2_D2'] + '/30_datamart_D2/CNA/NACR/ST_CUST'
BT_CUST_path        = env['GEN2_D2'] + '/30_datamart_D2/CNA/NACR/BT_CUST'

# COMMAND ----------

# MAGIC %md
# MAGIC ####BRING IN ST_CUST and BT_CUST INFO

# COMMAND ----------

# DBTITLE 1,STORE Info From ST_CUST Table
#STORE Info From ST_CUST Table for Bill-To Costco-CA  = 0324941
ST_CUST_df = (
    spark.read.parquet(ST_CUST_path)
    .select(
        col('ST_CUST_NBR'),
        col('ST_NAME'),
        col('BT_CUST_NBR'),
        col('ST_EXTERNAL_CUST_ID'),
        col('ST_CLUB_STORE_NBR'),
        col('ST_SELL_FROM_COUNTRY_CODE'),
        col('ST_HOLD_CODE'),
        col('ST_HOLD_CODE_DATE')
    )
    .withColumn("ST_STORE_NBR",regexp_extract(col("ST_EXTERNAL_CUST_ID"), r'(\d{4})$', 1) )
    .filter(col("BT_CUST_NBR") == "0324941")   )# Costco-CA Bill-To = 0324941

BT_CUST_df = spark.read.parquet(BT_CUST_path).select(
    col('BT_CUST_NBR').alias("BT_CUST_NBR1"),
    col('BT_NAME').alias("BT_NAME"))

# Join ST_CUST with BT_CUST
ST_CUST_df = ST_CUST_df.join(broadcast(BT_CUST_df), ST_CUST_df["BT_CUST_NBR"] == BT_CUST_df["BT_CUST_NBR1"], how="left").filter( (col("ST_HOLD_CODE") != "D"))

# COMMAND ----------

ST_CUST_df = (
    ST_CUST_df
    .withColumn(
        "ST_EXTERNAL_CUST_ID",
        when(
            col("ST_EXTERNAL_CUST_ID").isNull() |
            (trim(col("ST_EXTERNAL_CUST_ID")) == ""),
            lit("000")
        ).otherwise(col("ST_EXTERNAL_CUST_ID"))
    )
    .withColumn(
        "ST_STORE_NBR",
        when(
            col("ST_STORE_NBR").isNull() |
            (trim(col("ST_STORE_NBR")) == ""),
            lit("000")
        ).otherwise(col("ST_STORE_NBR"))
    )
)

# COMMAND ----------

# DBTITLE 1,ITEM_NUMBER & MSPN
CUST_PART_MAP = (   spark.read.parquet(CUST_PART_MAP_path)
    .filter(  (col("COUNTRY_CODE") == "CA") & (col("BT_CUST_NBR") == "0324941") )   )

CUST_PART_MAP = CUST_PART_MAP.select("MSPN_NBR","CUST_PART_NBR")
CUST_PART_MAP = CUST_PART_MAP.withColumn(    "CUST_PART_NBR",
                              when(col("CUST_PART_NBR").rlike(r"^\d{1,7}$"), lpad(col("CUST_PART_NBR"), 7, "0"))
                              .otherwise(col("CUST_PART_NBR")))

# COMMAND ----------

# MAGIC %md
# MAGIC ###BRING IN COSTCO CA FILE
# MAGIC

# COMMAND ----------

# DBTITLE 1,COSTCO SCHEMA
# For COSTCO_CA FILE
COSTCO_CA_Schema = StructType([
    StructField("Time", StringType(), True),
    StructField("Item", StringType(), True),
    StructField("Venue", StringType(), True), #Venue/Store
    StructField("DATE", StringType(), True), #Date YYMMDD
    StructField("Item_Number", StringType(), True), #Item Number = CPN
    StructField("STORE_NBR", StringType(), True), #Warehouse Code
    StructField("Warehouse_Name", StringType(), True), #Warehouse Name
    StructField("QTY", StringType(), True) #Gross_Units
    ])

# COMMAND ----------

# DBTITLE 1,Load Latest COSTCO_CA_YYYYMMDD.csv
# Movement files can be weekly (e.g., COSTCO_CA_YYYYMMDD.csv)
 # List directory and grab files matching the pattern
files = dbutils.fs.ls(COSTCO_CA_UPA_path) 
pattern = re.compile(r"COSTCO_CA_(\d{8})\.csv$")

dated = []
for f in files:
    m = pattern.search(f.name)
    if m:
        dated.append((m.group(1), f.path))

if not dated:
    raise FileNotFoundError("No files matching COSTCO_CA_YYYYMMDD.csv found.")

latest_yyyymmdd, latest_path = sorted(dated, key=lambda t: t[0])[-1]  # string max works for YYYYMMDD
print(f"👉 Selected COSTCO CA file : {latest_path}")


# COMMAND ----------

# DBTITLE 1,Add source_file and date
COSTCO_CA = (spark.read
                .option("header", True)
                .option("delimiter", ",")
                .option("mode", "PERMISSIVE")
                .schema(COSTCO_CA_Schema)
                .csv(latest_path))

columns = COSTCO_CA.columns
COSTCO_CA = COSTCO_CA.select([trim(col(c)).alias(c) for c in columns])

COSTCO_CA = (
    COSTCO_CA
    .select([when(col(c) == "", None).otherwise(col(c)).alias(c) for c in COSTCO_CA.columns])
    .dropna(how="all")
)

COSTCO_CA = (
    COSTCO_CA
        .withColumn("source_file", F.input_file_name())
        # Extract 8 digits before ".csv" and parse as a date
        .withColumn(
            "FILE_DATE",
            F.to_date(F.regexp_extract(F.col("source_file"), r"(\d{8})(?=\.csv)", 1), "yyyyMMdd")
        )
)
#COSTCO_CA.count()

# COMMAND ----------

# FIX ITEM NUMBER → FORCE Item Number = 7 DIGITS, NO LEADING ZEROS
COSTCO_CA = COSTCO_CA.withColumn( "Item_Number", regexp_extract(col("Item_Number"), r"(\d+)$", 1))
COSTCO_CA = COSTCO_CA.withColumn( "Item_Number", when(col("Item_Number").rlike(r"^\d+$"), lpad(col("Item_Number"), 7, "0")))

# enforce 7 digits
#COSTCO_CA = COSTCO_CA.withColumn(    "MSPN",
#    when(trim(col("MSPN")).rlike(r"^\d{5}$"), trim(col("MSPN"))).otherwise(None))

COSTCO_CA = COSTCO_CA.withColumn( "STORE_NBR", lpad(col("STORE_NBR").cast("string"), 4, "0"))

# COMMAND ----------

# DBTITLE 1,Get MSPN Info from CUST_PART_MAP
COSTCO_CA = (
    COSTCO_CA
    .join(
        broadcast(CUST_PART_MAP),
        COSTCO_CA["Item_Number"] == CUST_PART_MAP["CUST_PART_NBR"],
        "left"
    )
    .drop("Item_Number")
)

# COMMAND ----------

ST_CUST_Filtered = ST_CUST_df.select( col("ST_CUST_NBR"),col("ST_STORE_NBR"),  col("ST_EXTERNAL_CUST_ID")  )

# COMMAND ----------

# DBTITLE 1,Get STORE Info from ST_EXTERNAL_CUSTOMER_ID
COSTCO_CA = (
    COSTCO_CA
    .join(
        broadcast(ST_CUST_Filtered),
        COSTCO_CA["STORE_NBR"] == ST_CUST_Filtered["ST_STORE_NBR"],
        "left"
    )
    .withColumnRenamed("ST_EXTERNAL_CUST_ID", "STORE")
    .withColumnRenamed("MSPN_NBR", "MSPN")
    .drop("ST_STORE_NBR")
)

COSTCO_CA = COSTCO_CA.select("MSPN","DATE","QTY","STORE","STORE_NBR","FILE_DATE")

# COMMAND ----------

# MAGIC %md
# MAGIC #### Aggregate Quantities by Date, MSPN and Store

# COMMAND ----------

# AGGREGATION: Date × MSPN × Store
COSTCO_CA =COSTCO_CA.groupBy("DATE", "MSPN", "STORE", "FILE_DATE") \
                     .agg(sum("QTY").alias("TOTAL_QTY")) \
                     .orderBy("DATE", "MSPN", "STORE")


# COMMAND ----------

# MAGIC %md
# MAGIC ###CHECKING FOR VALID MSPNS

# COMMAND ----------

# DBTITLE 1,Importing Product Ref Tables
PRODUCT = (spark.read.parquet(PRODUCT_path).select(col('MSPN_NBR').cast('string').alias('MSPN_NBR2')))
PRODUCT2= PRODUCT.filter(((~col("MSPN_NBR2").substr(0,1).isin('A','B','C','D','E','F','G','H','J','K','L','M','N','Q','P','R','S','T','U','W','X','Y','Z'))) | (col("MSPN_NBR2").like('#ZZ%')))
PRODUCT2 = PRODUCT2.withColumn("MSPN_NBR2",trim(col("MSPN_NBR2")))
#PRODUCT2 = PRODUCT.filter(col("MSPN_NBR2").rlike("^[0-9]{7}$"))

# COMMAND ----------

# DBTITLE 1,Check for Valid MSPNs
# MSPN VALIDATION — JOIN WITH VALID PRODUCT MASTER
COSTCO_CA = COSTCO_CA.join(PRODUCT2, COSTCO_CA['MSPN'] == PRODUCT2['MSPN_NBR2'], 'left')
# INVALID MSPN FLAG
COSTCO_CA = COSTCO_CA.withColumn("INVALID_MSPN_FLAG", when(col("MSPN_NBR2").isNull(), 1).otherwise(0)).drop('MSPN_NBR2')

#INVALID_MSPN1 = COSTCO_CA.filter(COSTCO_CA['INVALID_MSPN'] == 1)

# COMMAND ----------

# MAGIC %md
# MAGIC ###CHECKING FOR VALID STORES

# COMMAND ----------

# DBTITLE 1,Preparing to Test for Valid Stores
ST_CUST_Filtered = (
    ST_CUST_df
        .withColumn("ST_EXTERNAL_CUST_ID3", trim(col("ST_EXTERNAL_CUST_ID")))
        .select(
            col("BT_CUST_NBR"),
            col("BT_NAME"),
            col("ST_CUST_NBR"),
            col("ST_EXTERNAL_CUST_ID3"),
            col("ST_CLUB_STORE_NBR")
        )
)

# COMMAND ----------

# DBTITLE 1,Get STORE Info
#Get STORE Info from ST_EXTERNAL_CUSTOMER_ID
COSTCO_CA = COSTCO_CA.join(ST_CUST_Filtered, COSTCO_CA['STORE'] == ST_CUST_Filtered['ST_EXTERNAL_CUST_ID3'], 'left')


# COMMAND ----------

# DBTITLE 1,Finding Invalid Stores
# Flag invalid store
COSTCO_CA = COSTCO_CA.withColumn('INVALID_STORE_FLAG', when(col('ST_EXTERNAL_CUST_ID3').isNull(), 1).otherwise(0))

COSTCO_CA = COSTCO_CA.drop('ST_EXTERNAL_CUST_ID3')

# COMMAND ----------

# MAGIC %md
# MAGIC ## Removing Invalid MSPN and Invalid Store

# COMMAND ----------

#INValid & Valid MSPN and STORE
COSTCO_CA_INVALID = COSTCO_CA.filter((col('INVALID_MSPN_FLAG') == 1) | (col('INVALID_STORE_FLAG') == 1))
COSTCO_CA_VALID   = COSTCO_CA.filter((col('INVALID_MSPN_FLAG') == 0) & (col('INVALID_STORE_FLAG') == 0)).distinct()   #Valid MSPN and STORE
COSTCO_CA_INVALID = COSTCO_CA_INVALID.fillna("")
print('Counts — VALID:', COSTCO_CA_VALID.count(), ' INVALID:', COSTCO_CA_INVALID.count())


# COMMAND ----------

# MAGIC %md
# MAGIC ###CREATE COLUMNS NEEDED FOR BLENDING (DAY_ST_SELLOUT format)

# COMMAND ----------

product_df = spark.read.parquet(PRODUCT_path).select(['MSPN_NBR','CAD_CODE'])
# Enrich valid rows with CAD_CODE and detailed ST_CUST 
COSTCO_CA_VALID = COSTCO_CA_VALID.join(product_df, COSTCO_CA_VALID.MSPN == product_df.MSPN_NBR, 'left').drop('MSPN_NBR','BT_NAME')

# COMMAND ----------

# DBTITLE 1,Build DAY_ST_SELLOUT fields
# Build DAY_ST_SELLOUT fields

COSTCO_CA2 = (
    COSTCO_CA_VALID
    .withColumn("COUNTRY_CODE", lit("CA"))
    .withColumn("CUST_PART_NBR", lit("&"))
    .withColumn("MSPN_NBR", col("MSPN"))
    .withColumn("SELLOUT_CUST_NBR", lit("&&&&&&&&&&"))
    .withColumn("ST_CUST_NBR", col("ST_CUST_NBR"))
    .withColumn("UNIQUE_CUST_ID", lit("&"))
    .withColumn("AS_WAS_BT_CUST_NBR", lit("0324941"))
    .withColumn("AS_WAS_UNIQUE_CUST_CLASS_ID", lit(""))
    .withColumn("INDIRECT_CUST_NBR", lit(""))
    .withColumn("LIGHT_MECH_SERV_IND", lit("&"))
    .withColumn("PRIMARY_CUST_NBR", lit(""))
    .withColumn("PRIMARY_DISTRIBUTOR_FLAG", lit(""))
    .withColumn("SELLOUT_CUST_GROUP_ID", lit("001"))
    .withColumn("SERVICE_FEE_FLAG", lit("&"))
    .withColumn("STORE_NBR", col("STORE"))
    .withColumn("TRANSMISSION_DATE", col("FILE_DATE"))
    .withColumn("CA_RETAIL_PRICE_PER_QTY", lit("0"))
    .withColumn("SELLOUT_ON_HAND_QTY", lit("0"))
    .withColumn("SELLOUT_ON_ORDER_QTY", lit("0"))
    .withColumn("SELLOUT_QTY", col("TOTAL_QTY"))
    .withColumn("US_RETAIL_PRICE_PER_QTY", lit("0"))
    .withColumn("CALENDAR_DATE", col("DATE"))
    .withColumn("UOM", lit("EA"))
    .withColumn("YYYYMM", F.date_format(col("DATE"), "yyyyMM"))
)



# COMMAND ----------

# Final selection in DAY_ST_SELLOUT 
COSTCO_CA2 = COSTCO_CA2.select('CALENDAR_DATE','COUNTRY_CODE','CUST_PART_NBR','MSPN_NBR','CAD_CODE','SELLOUT_CUST_NBR','ST_CUST_NBR','UNIQUE_CUST_ID','AS_WAS_BT_CUST_NBR','AS_WAS_UNIQUE_CUST_CLASS_ID','INDIRECT_CUST_NBR','LIGHT_MECH_SERV_IND','PRIMARY_CUST_NBR','PRIMARY_DISTRIBUTOR_FLAG','SELLOUT_CUST_GROUP_ID','SERVICE_FEE_FLAG','STORE_NBR','TRANSMISSION_DATE','UOM','CA_RETAIL_PRICE_PER_QTY','SELLOUT_ON_HAND_QTY','SELLOUT_ON_ORDER_QTY','SELLOUT_QTY','US_RETAIL_PRICE_PER_QTY')

COSTCO_CA2 = COSTCO_CA2.withColumn(
    "CALENDAR_DATE",
    F.coalesce(
        F.to_date(F.col("CALENDAR_DATE"), "M/d/yyyy"),
        F.to_date(F.col("CALENDAR_DATE"), "MM/dd/yyyy"),
        F.to_date(F.col("CALENDAR_DATE"), "M/dd/yyyy"),
        F.to_date(F.col("CALENDAR_DATE"), "MM/d/yyyy"),
        F.to_date(F.col("CALENDAR_DATE"), "yyyyMMdd")
    )
)

COSTCO_CA2 = COSTCO_CA2.withColumn(
    "YYYYMM",
    F.date_format(F.col("CALENDAR_DATE"), "yyyyMM")
)


# COMMAND ----------

# MAGIC %md
# MAGIC ##OUTPUT COSTCO CA UPA INVALIDS

# COMMAND ----------

COSTCO_CA_UPA_INVALIDS_path = env['GEN2_D2'] + '/20_datastore_D2/SZA/SELLOUT/SELLOUT_UPA_INVALID/'
#dbutils.fs.rm(COSTCO_CA_UPA_INVALIDS_path, True)
(
COSTCO_CA_INVALID.write
        .format("delta")
        .mode("append")
        .option('mergeSchema', 'true')
        .save(COSTCO_CA_UPA_INVALIDS_path)
)

print(f"Delta table written to {COSTCO_CA_UPA_INVALIDS_path}")

if DeltaTable.isDeltaTable(spark, COSTCO_CA_UPA_INVALIDS_path):
    delta_table = DeltaTable.forPath(spark, COSTCO_CA_UPA_INVALIDS_path)

    spark.sql(f"OPTIMIZE delta.`{COSTCO_CA_UPA_INVALIDS_path}`")
    delta_table.vacuum()    # Vacuum the Delta Table
    
    print("Delta table optimized and vacuumed successfully.")
else:
    raise ValueError(f"Path is not a Delta table: {COSTCO_CA_UPA_INVALIDS_path}")
       

# COMMAND ----------

spark.conf.set("sza.sellout_upa_invalid", COSTCO_CA_UPA_INVALIDS_path)

# COMMAND ----------

# MAGIC %sql
# MAGIC --DROP TABLE IF EXISTS hive_metastore.sza.sellout_upa_invalid;
# MAGIC --select * from  hive_metastore.sza.sellout_upa_invalid where BT_CUST_NBR =  '0324941' 
# MAGIC CREATE TABLE if NOT EXISTS hive_metastore.sza.sellout_upa_invalid
# MAGIC USING DELTA
# MAGIC LOCATION '${sza.sellout_upa_invalid}';

# COMMAND ----------

# MAGIC %md
# MAGIC ###OUTPUT SELLOUT_UPA_VALID (BLENDING)

# COMMAND ----------

key_columns=['AS_WAS_BT_CUST_NBR','CALENDAR_DATE','MSPN_NBR','STORE_NBR']
day_st_sellout_column_name=['CALENDAR_DATE', 'COUNTRY_CODE', 'CUST_PART_NBR', 'MSPN_NBR','CAD_CODE','SELLOUT_CUST_NBR','ST_CUST_NBR','UNIQUE_CUST_ID', 'AS_WAS_BT_CUST_NBR', 'AS_WAS_UNIQUE_CUST_CLASS_ID', 'INDIRECT_CUST_NBR', 'LIGHT_MECH_SERV_IND', 'PRIMARY_CUST_NBR', 'PRIMARY_DISTRIBUTOR_FLAG', 'SELLOUT_CUST_GROUP_ID','SERVICE_FEE_FLAG', 'STORE_NBR', 'TRANSMISSION_DATE', 'UOM', 'CA_RETAIL_PRICE_PER_QTY', 'SELLOUT_ON_HAND_QTY', 'SELLOUT_ON_ORDER_QTY', 'SELLOUT_QTY', 'US_RETAIL_PRICE_PER_QTY']

# COMMAND ----------

#Target for 20_datastore_D2 delta files
#DAY_ST_SELLOUT_UPA_path = env['GEN2_D2'] + '/20_datastore_D2/SZA/SELLOUT/DAY_ST_SELLOUT_UPA/'
SELLOUT_UPA_VALID_path = env['GEN2_D2'] + '/20_datastore_D2/SZA/SELLOUT/SELLOUT_UPA_VALID/'

source = COSTCO_CA2
spark.conf.set("spark.databricks.delta.schema.autoMerge.enabled", "true")      # merge-on-schema-evolution
spark.conf.set("spark.databricks.delta.optimizeWrite.enabled", "true")         # write fewer, larger files
spark.conf.set("spark.databricks.delta.autoCompact.enabled", "true")           # auto compact small files


# ---------------------------------------------------
# 1) Initialize the table if it doesn't exist
# ---------------------------------------------------
if not DeltaTable.isDeltaTable(spark, SELLOUT_UPA_VALID_path):
    # Use the source schema — ensure `source` exists and has the intended columns
    (source.select(day_st_sellout_column_name)  # keep only expected columns
           .limit(0)
           .write
           .format("delta")
           .mode("overwrite")
           .save(SELLOUT_UPA_VALID_path))

# ---------------------------------------------------
# 2) De-duplicate the SOURCE on the merge keys
#    - If multiple rows per key exist in source, keep the latest by TRANSMISSION_DATE
#      (fallback to _ingest_ts if you have one; otherwise, use any deterministic rule)
# ---------------------------------------------------
# Ensure all needed columns are present in `source`
source_trim = source.select(*day_st_sellout_column_name)

# Build a deterministic "latest" selection rule; adjust ordering as needed.
order_cols = [
    F.col("TRANSMISSION_DATE").cast("timestamp"),  # prefer freshest transmission
    F.col("CALENDAR_DATE").cast("date")
]

w = Window.partitionBy(*[F.col(c) for c in key_columns]).orderBy(*[c.desc_nulls_last() for c in order_cols])

source_dedup = (source_trim
    .withColumn("_rn", F.row_number().over(w))
    .filter(F.col("_rn") == 1)
    .drop("_rn")
)

t = DeltaTable.forPath(spark, SELLOUT_UPA_VALID_path)  # reload handle

# ---------------------------------------------------
# 3) Build the MERGE set mapping for all columns
# ---------------------------------------------------
# Create a dict {col: "s.`col`"} for whenMatchedUpdate
set_expr = {c: F.col(f"s.`{c}`") for c in day_st_sellout_column_name}
non_key_cols = [c for c in day_st_sellout_column_name if c not in key_columns]

# Update only when at least one non-key column actually changed (null-safe)
# NOT (t.c <=> s.c) captures differences including null transitions
changed_predicates = [F.expr(f"NOT (t.`{c}` <=> s.`{c}`)") for c in non_key_cols]
changed_any = None
for p in changed_predicates:
    changed_any = p if changed_any is None else (changed_any | p)

# ---------------------------------------------------
# 4) Execute the MERGE
#    - Key-based match ensures updates for existing rows.
#    - Insert only when key not present in target.
#    - Source is deduped, so no multi-match errors and no duplicate inserts.
# ---------------------------------------------------
t.alias("t").merge(
    source_dedup.alias("s"),
    " AND ".join([f"t.`{c}` = s.`{c}`" for c in key_columns])
).whenMatchedUpdate(
    set=set_expr
).whenNotMatchedInsert(
    values={c: F.col(f"s.`{c}`") for c in day_st_sellout_column_name}
).execute()

print(f"Merge complete → {SELLOUT_UPA_VALID_path}")

# ---------------------------------------------------
# 5) Maintenance
# ---------------------------------------------------
spark.sql(f"OPTIMIZE delta.`{SELLOUT_UPA_VALID_path}`")
DeltaTable.forPath(spark, SELLOUT_UPA_VALID_path).vacuum()  # default retention

print("Delta table optimized and vacuumed successfully.")


# COMMAND ----------

spark.conf.set("sza.sellout_upa_valid", SELLOUT_UPA_VALID_path) 

# COMMAND ----------

# MAGIC %sql
# MAGIC create table if not exists hive_metastore.sza.sellout_upa_valid
# MAGIC using delta 
# MAGIC location '${sza.sellout_upa_valid}'