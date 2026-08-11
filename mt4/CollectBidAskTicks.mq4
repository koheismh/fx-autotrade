//+------------------------------------------------------------------+
//|                                          CollectBidAskTicks.mq4  |
//| Read-only live Bid/Ask collector for the fx-autotrade pipeline  |
//+------------------------------------------------------------------+
#property copyright "fx-autotrade project"
#property link      "https://docs.mql4.com/en/basis/function/events"
#property version   "1.00"
#property strict
#property description "Read-only live Bid/Ask collector. It never sends or modifies orders."

input string InpOutputDirectory       = "fx-autotrade\\raw";
input string InpFilePrefix            = "mt4";
input bool   InpUseCommonFolder       = true;
input bool   InpResumeExisting        = true;
input int    InpFlushEveryTicks       = 10;
input int    InpMaxRecoveryRows       = 2000000;
input long   InpMaxFileBytes          = 536870912;
input int    InpMaxResumeClockSkewMs  = 5000;
input int    InpStaleFinalizeLookbackDays = 31;
input bool   InpAllowStrategyTester   = false;

#define SYNTHETIC_TICK_FLAG_BID 2
#define SYNTHETIC_TICK_FLAG_ASK 4
#define SPEC_ERROR_NOT_SUPPORTED 9001
#define SPEC_ERROR_VALUE_UNAVAILABLE 9002

const string TICK_HEADER="timestamp_msc,timestamp_utc,bid,ask,flags";
const string TICK_EXPORT_ID_KEY="fx_autotrade_export_id";
const string SPEC_HEADER="key,type,value,status,error_code";
const string EXPORTER_VERSION="mt4-live-1.0.0";
const string SPEC_SCHEMA_VERSION="2";

int      g_tick_handle=INVALID_HANDLE;
int      g_lock_handle=INVALID_HANDLE;
string   g_output_directory="";
string   g_prefix="";
string   g_symbol="";
string   g_symbol_token="";
string   g_source_token="";
string   g_current_day="";
string   g_tick_path="";
string   g_tick_final_path="";
string   g_spec_partial_path="";
string   g_spec_final_path="";
int      g_digits=0;
long     g_last_timestamp_msc=-1;
double   g_previous_bid=0.0;
double   g_previous_ask=0.0;
bool     g_has_previous=false;
long     g_file_row_count=0;
long     g_file_first_timestamp=-1;
long     g_file_invalid_quotes=0;
long     g_file_inverted_spreads=0;
int      g_rows_since_flush=0;
long     g_session_rows=0;
long     g_invalid_quotes=0;
bool     g_fatal=false;
datetime g_clock_anchor_gmt=0;
uint     g_clock_anchor_counter=0;

//+------------------------------------------------------------------+
//| Path and CSV helpers                                             |
//+------------------------------------------------------------------+
bool NormalizeOutputDirectory(const string requested,string &normalized)
  {
   normalized=requested;
   StringReplace(normalized,"/","\\");

   while(StringLen(normalized)>0 &&
         StringSubstr(normalized,StringLen(normalized)-1,1)=="\\")
      normalized=StringSubstr(normalized,0,StringLen(normalized)-1);

   if(StringLen(normalized)==0 || StringSubstr(normalized,0,1)=="\\")
      return(false);

   if(StringFind(normalized,"..")>=0 || StringFind(normalized,":")>=0 ||
      StringFind(normalized,"*")>=0 || StringFind(normalized,"?")>=0 ||
      StringFind(normalized,"\"")>=0 || StringFind(normalized,"<")>=0 ||
      StringFind(normalized,">")>=0 || StringFind(normalized,"|")>=0 ||
      StringFind(normalized,"\r")>=0 || StringFind(normalized,"\n")>=0)
      return(false);

   return(true);
  }

string SafeFileToken(const string source)
  {
   string result="";
   for(int i=0;i<StringLen(source);i++)
     {
      int value=StringGetCharacter(source,i);
      bool allowed=(value>=48 && value<=57) ||
                   (value>=65 && value<=90) ||
                   (value>=97 && value<=122) ||
                   value==45 || value==95;
      result+=(allowed ? StringSubstr(source,i,1) : "_");
     }
   return(StringLen(result)>0 ? result : "collector");
  }

string ExportIdForDay(const string day)
  {
   string source_part=g_source_token;
   if(StringLen(source_part)>50)
      source_part=StringSubstr(source_part,0,50);
   string symbol_part=g_symbol_token;
   if(StringLen(symbol_part)>50)
      symbol_part=StringSubstr(symbol_part,0,50);
   return("mt4-"+source_part+"-"+symbol_part+"-"+day);
  }

string CurrentSourceToken()
  {
   string company=SafeFileToken(AccountCompany());
   string server=SafeFileToken(AccountServer());
   if(StringLen(company)>40)
      company=StringSubstr(company,0,40);
   if(StringLen(server)>40)
      server=StringSubstr(server,0,40);
   return(company+"_"+server);
  }

int FileLocationFlag()
  {
   return(InpUseCommonFolder ? FILE_COMMON : 0);
  }

int OpenTextForWrite(const string path)
  {
   int flags=FILE_WRITE|FILE_TXT|FILE_ANSI|FILE_SHARE_READ;
   if(InpUseCommonFolder)
      flags|=FILE_COMMON;
   ResetLastError();
   return(FileOpen(path,flags,(short)0,CP_UTF8));
  }

int OpenTextForRead(const string path)
  {
   int flags=FILE_READ|FILE_TXT|FILE_ANSI|FILE_SHARE_READ;
   if(InpUseCommonFolder)
      flags|=FILE_COMMON;
   ResetLastError();
   return(FileOpen(path,flags,(short)0,CP_UTF8));
  }

int OpenTextForAppend(const string path)
  {
   // FILE_SHARE_WRITE is intentionally omitted: only one collector may write.
   int flags=FILE_READ|FILE_WRITE|FILE_TXT|FILE_ANSI|FILE_SHARE_READ;
   if(InpUseCommonFolder)
      flags|=FILE_COMMON;
   ResetLastError();
   int handle=FileOpen(path,flags,(short)0,CP_UTF8);
   if(handle==INVALID_HANDLE)
      return(INVALID_HANDLE);
   if(!FileSeek(handle,0,SEEK_END))
     {
      PrintFormat("FileSeek(SEEK_END) failed for '%s'. Error %d",path,GetLastError());
      FileClose(handle);
      return(INVALID_HANDLE);
     }
   return(handle);
  }

bool FileEndsWithLineBreak(const string path,bool &ends_with_line_break)
  {
   ends_with_line_break=false;
   int flags=FILE_READ|FILE_BIN|FILE_SHARE_READ;
   if(InpUseCommonFolder)
      flags|=FILE_COMMON;
   ResetLastError();
   int handle=FileOpen(path,flags);
   if(handle==INVALID_HANDLE)
     {
      PrintFormat("Unable to inspect the final byte of '%s'. Error %d",
                  path,GetLastError());
      return(false);
     }
   ulong size=FileSize(handle);
   if(size>0)
     {
      if(!FileSeek(handle,(long)size-1,SEEK_SET))
        {
         PrintFormat("Unable to seek to the final byte of '%s'. Error %d",
                     path,GetLastError());
         FileClose(handle);
         return(false);
        }
      int final_byte=FileReadInteger(handle,CHAR_VALUE);
      // Tick files are emitted as CRLF. A trailing CR without LF is a torn
      // final write, not a completed line.
      ends_with_line_break=(final_byte==10);
     }
   FileClose(handle);
   return(true);
  }

bool WriteText(const int handle,const string text)
  {
   ResetLastError();
   uint written=FileWriteString(handle,text);
   if(written==0 && StringLen(text)>0)
     {
      PrintFormat("FileWriteString failed. Error %d",GetLastError());
      return(false);
     }
   return(true);
  }

string CsvEscape(const string source)
  {
   string result=source;
   bool quoted=(StringFind(result,",")>=0 || StringFind(result,"\"")>=0 ||
                StringFind(result,"\r")>=0 || StringFind(result,"\n")>=0);
   if(!quoted)
      return(result);
   StringReplace(result,"\"","\"\"");
   return("\""+result+"\"");
  }

bool DeleteGeneratedFile(const string path)
  {
   int location=FileLocationFlag();
   if(!FileIsExist(path,location))
      return(true);
   ResetLastError();
   if(!FileDelete(path,location))
     {
      PrintFormat("Unable to delete generated temporary file '%s'. Error %d",
                  path,GetLastError());
      return(false);
     }
   return(true);
  }

bool MoveNew(const string source,const string destination)
  {
   int location=FileLocationFlag();
   ResetLastError();
   if(!FileMove(source,location,destination,location))
     {
      PrintFormat("FileMove failed: '%s' -> '%s'. Error %d",
                  source,destination,GetLastError());
      return(false);
     }
   return(true);
  }

//+------------------------------------------------------------------+
//| UTC receipt clock                                                |
//+------------------------------------------------------------------+
string FormatUtcMilliseconds(const long time_msc)
  {
   if(time_msc<0)
      return("");
   datetime seconds=(datetime)(time_msc/1000);
   int milliseconds=(int)(time_msc%1000);
   MqlDateTime value={};
   if(!TimeToStruct(seconds,value))
      return("");
   return(StringFormat("%04d-%02d-%02dT%02d:%02d:%02d.%03dZ",
                       value.year,value.mon,value.day,
                       value.hour,value.min,value.sec,milliseconds));
  }

string UtcDayTokenFromMilliseconds(const long time_msc)
  {
   if(time_msc<0)
      return("");
   MqlDateTime value={};
   if(!TimeToStruct((datetime)(time_msc/1000),value))
      return("");
   return(StringFormat("%04d%02d%02d",value.year,value.mon,value.day));
  }

string CurrentUtcDayToken()
  {
   datetime now=TimeGMT();
   if(now<=0)
      return("");
   return(UtcDayTokenFromMilliseconds((long)now*1000));
  }

void ResetReceiptClock()
  {
   g_clock_anchor_gmt=TimeGMT();
   g_clock_anchor_counter=GetTickCount();
  }

long NextReceiptTimestampMilliseconds()
  {
   uint now_counter=GetTickCount();
   datetime now_gmt=TimeGMT();
   uint elapsed=now_counter-g_clock_anchor_counter;
   long wall_floor=(long)now_gmt*1000;
   if(now_gmt<=0 ||
      g_last_timestamp_msc>wall_floor+(long)InpMaxResumeClockSkewMs)
      return(-1);
   long candidate=(long)g_clock_anchor_gmt*1000+(long)elapsed;

   // TimeGMT has one-second resolution. Re-anchor at a wall-clock boundary,
   // hourly, or whenever the monotonic estimate diverges materially.
   if(elapsed>3600000 || candidate<wall_floor || candidate>=wall_floor+2000)
     {
      g_clock_anchor_gmt=now_gmt;
      g_clock_anchor_counter=now_counter;
      candidate=wall_floor;
     }

   if(candidate<=g_last_timestamp_msc)
      candidate=g_last_timestamp_msc+1;
   return(candidate);
  }

//+------------------------------------------------------------------+
//| Strict recovery parser                                           |
//+------------------------------------------------------------------+
bool IsUnsignedIntegerText(const string value)
  {
   int length=StringLen(value);
   if(length<1 || length>19)
      return(false);
   for(int i=0;i<length;i++)
     {
      int character=StringGetCharacter(value,i);
      if(character<48 || character>57)
         return(false);
     }
   return(true);
  }

bool IsDecimalText(const string value)
  {
   int length=StringLen(value);
   if(length<1 || length>64)
      return(false);
   int decimal_points=0;
   int digits=0;
   for(int i=0;i<length;i++)
     {
      int character=StringGetCharacter(value,i);
      if(i==0 && character==45 && length>1)
         continue;
      if(character>=48 && character<=57)
        {
         digits++;
         continue;
        }
      if(character==46)
        {
         decimal_points++;
         if(decimal_points>1)
            return(false);
         continue;
        }
      return(false);
     }
   return(digits>0);
  }

bool ParseTickRow(const string line,long &timestamp_msc,double &bid,
                  double &ask,int &flags)
  {
   string fields[];
   ushort separator=StringGetCharacter(",",0);
   int count=StringSplit(line,separator,fields);
   if(count!=5)
      return(false);
   if(!IsUnsignedIntegerText(fields[0]) ||
       !IsDecimalText(fields[2]) ||
       !IsDecimalText(fields[3]) ||
      !IsUnsignedIntegerText(fields[4]))
      return(false);

   timestamp_msc=StringToInteger(fields[0]);
   bid=StringToDouble(fields[2]);
   ask=StringToDouble(fields[3]);
   flags=(int)StringToInteger(fields[4]);

   if(timestamp_msc<0 || (flags!=0 && flags!=SYNTHETIC_TICK_FLAG_BID &&
      flags!=SYNTHETIC_TICK_FLAG_ASK &&
      flags!=(SYNTHETIC_TICK_FLAG_BID|SYNTHETIC_TICK_FLAG_ASK)))
      return(false);
   if(fields[1]!=FormatUtcMilliseconds(timestamp_msc))
      return(false);
   return(true);
  }

string TickRow(const long timestamp_msc,const double bid,const double ask,
               const int flags)
  {
   return(IntegerToString(timestamp_msc)+","+
          FormatUtcMilliseconds(timestamp_msc)+","+
          DoubleToString(bid,g_digits)+","+
          DoubleToString(ask,g_digits)+","+
          IntegerToString(flags)+"\r\n");
  }

//+------------------------------------------------------------------+
//| Crash recovery: rebuild a canonical file, dropping only an       |
//| unterminated incomplete final row and exact consecutive dupes.   |
//+------------------------------------------------------------------+
bool CreateNewTickFile(const string path,const string day)
  {
   string temporary=path+".recovering";
   int output=OpenTextForWrite(temporary);
   if(output==INVALID_HANDLE)
     {
      PrintFormat("Unable to create '%s'. Error %d",temporary,GetLastError());
      return(false);
     }
   bool ok=WriteText(output,TICK_EXPORT_ID_KEY+","+ExportIdForDay(day)+"\r\n"+
                            TICK_HEADER+"\r\n");
   FileFlush(output);
   FileClose(output);
   if(!ok)
      return(false);
   return(MoveNew(temporary,path));
  }

bool RecoverTickFile(const string path,const string expected_day,
                      long &last_timestamp,double &last_bid,double &last_ask,
                      bool &has_previous,long &row_count,long &first_timestamp,
                      long &invalid_quote_count,long &inverted_spread_count)
  {
   int input_handle=OpenTextForRead(path);
   if(input_handle==INVALID_HANDLE)
     {
      PrintFormat("Unable to open existing tick file '%s'. Error %d",path,GetLastError());
      return(false);
     }

   ulong source_size=FileSize(input_handle);
   if(source_size>(ulong)InpMaxFileBytes)
     {
      PrintFormat("Existing tick file exceeds InpMaxFileBytes: %I64u",source_size);
      FileClose(input_handle);
      return(false);
     }

   bool source_ends_with_line_break=false;
   if(!FileEndsWithLineBreak(path,source_ends_with_line_break))
     {
      FileClose(input_handle);
      return(false);
     }

   string export_binding=FileReadString(input_handle);
   string expected_binding=TICK_EXPORT_ID_KEY+","+ExportIdForDay(expected_day);
   if(export_binding!=expected_binding)
     {
      PrintFormat("Tick export_id binding mismatch in '%s'.",path);
      FileClose(input_handle);
      return(false);
     }

   string header=FileReadString(input_handle);
   if(header!=TICK_HEADER)
     {
      PrintFormat("Tick file header mismatch in '%s'.",path);
      FileClose(input_handle);
      return(false);
     }
   if(FileIsEnding(input_handle) && !source_ends_with_line_break)
     {
      PrintFormat("Unterminated tick header found in '%s'; recovery stopped.",path);
      FileClose(input_handle);
      return(false);
     }

   string temporary=path+".recovering";
   int output=OpenTextForWrite(temporary);
   if(output==INVALID_HANDLE)
     {
      PrintFormat("Unable to create recovery file '%s'. Error %d",
                  temporary,GetLastError());
      FileClose(input_handle);
      return(false);
     }
   if(!WriteText(output,expected_binding+"\r\n"+TICK_HEADER+"\r\n"))
     {
      FileClose(input_handle);
      FileClose(output);
      return(false);
     }

   long recovered_rows=0;
   long dropped_duplicates=0;
   bool repaired_tail=false;
   int previous_flags=-1;
   last_timestamp=-1;
   last_bid=0.0;
   last_ask=0.0;
   has_previous=false;
   row_count=0;
   first_timestamp=-1;
   invalid_quote_count=0;
   inverted_spread_count=0;

   while(!FileIsEnding(input_handle))
     {
      string line=FileReadString(input_handle);
      if(StringLen(line)==0)
        {
         PrintFormat("Blank/corrupt line found in '%s'; refusing destructive tail repair.",
                     path);
         FileClose(input_handle);
         FileClose(output);
         return(false);
         }

      long timestamp=0;
      double bid=0.0;
      double ask=0.0;
      int flags=0;
       if(!ParseTickRow(line,timestamp,bid,ask,flags))
         {
         // A crash can leave only the final FileWriteString call without its
         // CR/LF. Never discard a corrupt newline-terminated row or any row
         // followed by more data: that would hide middle-file corruption.
         if(FileIsEnding(input_handle) && !source_ends_with_line_break)
           {
            repaired_tail=true;
            break;
           }
         PrintFormat("Corrupt non-tail row found in '%s'; recovery stopped.",path);
         FileClose(input_handle);
         FileClose(output);
         return(false);
        }
       if(UtcDayTokenFromMilliseconds(timestamp)!=expected_day)
         {
          PrintFormat("UTC-day mismatch found in '%s'; recovery stopped.",path);
          FileClose(input_handle);
          FileClose(output);
          return(false);
         }

      if(has_previous && timestamp==last_timestamp && bid==last_bid &&
         ask==last_ask && flags==previous_flags)
        {
         dropped_duplicates++;
         continue;
        }
       if(has_previous && timestamp<=last_timestamp)
         {
         PrintFormat("Non-increasing timestamp found in '%s'; recovery stopped.",path);
         FileClose(input_handle);
         FileClose(output);
         return(false);
         }
      if(recovered_rows>=InpMaxRecoveryRows)
        {
         PrintFormat("Recovery row limit exceeded (%d).",InpMaxRecoveryRows);
         FileClose(input_handle);
         FileClose(output);
         return(false);
        }
      if(!WriteText(output,TickRow(timestamp,bid,ask,flags)))
        {
         FileClose(input_handle);
         FileClose(output);
         return(false);
        }

       if(recovered_rows==0)
          first_timestamp=timestamp;
       recovered_rows++;
       if(bid<=0.0 || ask<=0.0)
          invalid_quote_count++;
       if(ask<bid)
          inverted_spread_count++;
       last_timestamp=timestamp;
      last_bid=bid;
      last_ask=ask;
       previous_flags=flags;
       has_previous=true;
       if(FileIsEnding(input_handle) && !source_ends_with_line_break)
          repaired_tail=true;
      }

   FileFlush(output);
   FileClose(input_handle);
   FileClose(output);

   if(!repaired_tail && dropped_duplicates==0)
     {
      if(!DeleteGeneratedFile(temporary))
         PrintFormat("WARNING: validated original retained; stale temp remains: '%s'",
                     temporary);
      PrintFormat("Validated existing tick file '%s': rows=%I64d",path,recovered_rows);
      row_count=recovered_rows;
      return(true);
     }

   string backup=path+".recovery_backup_"+IntegerToString(TimeGMT())+"_"+
                 IntegerToString(GetTickCount());
   if(!MoveNew(path,backup))
      return(false);
   if(!MoveNew(temporary,path))
     {
      if(!MoveNew(backup,path))
         PrintFormat("CRITICAL: original remains at backup path '%s'.",backup);
      return(false);
     }

   if(repaired_tail || dropped_duplicates>0)
      PrintFormat("Recovered '%s': rows=%I64d tail_repaired=%s exact_duplicates_dropped=%I64d",
                  path,recovered_rows,(repaired_tail ? "true" : "false"),
                  dropped_duplicates);
   PrintFormat("Recovery backup retained at '%s'.",backup);
   row_count=recovered_rows;
   return(true);
  }

//+------------------------------------------------------------------+
//| Symbol-spec snapshot                                             |
//+------------------------------------------------------------------+
string SpecRowText(const string key,const string type,const string value,
                   const bool ok,const int error_code)
  {
   return(CsvEscape(key)+","+CsvEscape(type)+","+CsvEscape(value)+","+
          (ok ? "ok" : "error")+","+
          IntegerToString(ok ? 0 : error_code));
  }

bool WriteSpecRow(const int handle,const string key,const string type,
                  const string value,const bool ok,const int error_code)
  {
   return(WriteText(handle,SpecRowText(key,type,value,ok,error_code)+"\r\n"));
  }

bool WriteSymbolDouble(const int handle,const string key,
                       const ENUM_SYMBOL_INFO_DOUBLE property)
  {
   double value=0.0;
   ResetLastError();
   bool ok=SymbolInfoDouble(g_symbol,property,value);
   int error=(ok ? 0 : GetLastError());
   return(WriteSpecRow(handle,key,"double",
                       ok ? DoubleToString(value,16) : "",ok,error));
  }

bool WriteSymbolInteger(const int handle,const string key,
                        const ENUM_SYMBOL_INFO_INTEGER property)
  {
   long value=0;
   ResetLastError();
   bool ok=SymbolInfoInteger(g_symbol,property,value);
   int error=(ok ? 0 : GetLastError());
   return(WriteSpecRow(handle,key,"integer",
                       ok ? IntegerToString(value) : "",ok,error));
  }

bool WriteSymbolString(const int handle,const string key,
                       const ENUM_SYMBOL_INFO_STRING property)
  {
   string value="";
   ResetLastError();
   bool ok=SymbolInfoString(g_symbol,property,value);
   int error=(ok ? 0 : GetLastError());
   return(WriteSpecRow(handle,key,"string",ok ? value : "",ok,error));
  }

bool WriteUnsupportedSpec(const int handle,const string key,const string type)
  {
   return(WriteSpecRow(handle,key,type,"",false,SPEC_ERROR_NOT_SUPPORTED));
  }

bool WriteUnavailableSpec(const int handle,const string key,const string type)
  {
   return(WriteSpecRow(handle,key,type,"",false,SPEC_ERROR_VALUE_UNAVAILABLE));
  }

bool ValidateActiveSpecIdentity(const string path,const string day)
  {
   int handle=OpenTextForRead(path);
   if(handle==INVALID_HANDLE)
     {
      PrintFormat("Unable to validate active symbol spec '%s'. Error %d",
                  path,GetLastError());
      return(false);
     }
   bool ok=true;
   ok=ok && FileReadString(handle)==SPEC_HEADER;
   ok=ok && FileReadString(handle)==SpecRowText("schema_version","string",
                                                SPEC_SCHEMA_VERSION,true,0);
   ok=ok && FileReadString(handle)==SpecRowText("exporter_version","string",
                                                EXPORTER_VERSION,true,0);
   ok=ok && FileReadString(handle)==SpecRowText("export_id","string",
                                                ExportIdForDay(day),true,0);
   // captured_at_utc varies between restarts; consume it but bind all source
   // identity fields exactly before allowing append.
   string captured_line=FileReadString(handle);
   ok=ok && StringFind(captured_line,"captured_at_utc,datetime,")==0;
   string company=AccountCompany();
   string server=AccountServer();
   ok=ok && FileReadString(handle)==SpecRowText("broker_company","string",company,
                                                StringLen(company)>0,
                                                SPEC_ERROR_VALUE_UNAVAILABLE);
   ok=ok && FileReadString(handle)==SpecRowText("server","string",server,
                                                StringLen(server)>0,
                                                SPEC_ERROR_VALUE_UNAVAILABLE);
   ok=ok && FileReadString(handle)==SpecRowText("symbol","string",g_symbol,true,0);
   FileClose(handle);
   if(!ok)
      PrintFormat("Active symbol spec identity mismatch in '%s'.",path);
   return(ok);
  }

bool WriteSymbolSpecSnapshot(const string day,const bool finalized,
                             const long row_count,const long first_timestamp,
                             const long last_timestamp,
                             const long invalid_quote_count,
                             const long inverted_spread_count)
  {
   if(finalized && (row_count<1 || first_timestamp<0 ||
      last_timestamp<first_timestamp ||
      UtcDayTokenFromMilliseconds(first_timestamp)!=day ||
      UtcDayTokenFromMilliseconds(last_timestamp)!=day))
     {
      PrintFormat("Refusing invalid final symbol-spec statistics for UTC day %s.",day);
      return(false);
     }
   if(FileIsExist(g_spec_final_path,FileLocationFlag()))
     {
      PrintFormat("Final symbol spec already exists; refusing overwrite: '%s'",
                  g_spec_final_path);
      return(false);
     }

   int handle=OpenTextForWrite(g_spec_partial_path);
   if(handle==INVALID_HANDLE)
     {
      PrintFormat("Unable to create symbol spec '%s'. Error %d",
                  g_spec_partial_path,GetLastError());
      return(false);
     }

   bool ok=WriteText(handle,SPEC_HEADER+"\r\n");
   long captured_msc=(long)TimeGMT()*1000;
   if(finalized && captured_msc<last_timestamp)
      captured_msc=last_timestamp;
   string company=AccountCompany();
   string server=AccountServer();

   ok=ok && WriteSpecRow(handle,"schema_version","string",SPEC_SCHEMA_VERSION,true,0);
   ok=ok && WriteSpecRow(handle,"exporter_version","string",EXPORTER_VERSION,true,0);
   ok=ok && WriteSpecRow(handle,"export_id","string",ExportIdForDay(day),true,0);
   ok=ok && WriteSpecRow(handle,"captured_at_utc","datetime",
                         captured_msc>0 ? FormatUtcMilliseconds(captured_msc) : "",
                         captured_msc>0,SPEC_ERROR_VALUE_UNAVAILABLE);
   ok=ok && WriteSpecRow(handle,"broker_company","string",company,
                         StringLen(company)>0,SPEC_ERROR_VALUE_UNAVAILABLE);
   ok=ok && WriteSpecRow(handle,"server","string",server,
                         StringLen(server)>0,SPEC_ERROR_VALUE_UNAVAILABLE);
   ok=ok && WriteSpecRow(handle,"symbol","string",g_symbol,true,0);

   ok=ok && WriteSymbolInteger(handle,"digits",SYMBOL_DIGITS);
   ok=ok && WriteSymbolDouble(handle,"point",SYMBOL_POINT);
   ok=ok && WriteSymbolDouble(handle,"tick_size",SYMBOL_TRADE_TICK_SIZE);
   ok=ok && WriteSymbolDouble(handle,"tick_value",SYMBOL_TRADE_TICK_VALUE);
   ok=ok && WriteUnsupportedSpec(handle,"tick_value_profit","double");
   ok=ok && WriteUnsupportedSpec(handle,"tick_value_loss","double");
   ok=ok && WriteSymbolDouble(handle,"contract_size",SYMBOL_TRADE_CONTRACT_SIZE);
   ok=ok && WriteSymbolDouble(handle,"volume_min",SYMBOL_VOLUME_MIN);
   ok=ok && WriteSymbolDouble(handle,"volume_step",SYMBOL_VOLUME_STEP);
   ok=ok && WriteSymbolDouble(handle,"volume_max",SYMBOL_VOLUME_MAX);
   ok=ok && WriteSymbolDouble(handle,"margin_initial",SYMBOL_MARGIN_INITIAL);
   ok=ok && WriteSymbolDouble(handle,"margin_maintenance",SYMBOL_MARGIN_MAINTENANCE);
   ok=ok && WriteSymbolString(handle,"currency_base",SYMBOL_CURRENCY_BASE);
   ok=ok && WriteSymbolString(handle,"currency_profit",SYMBOL_CURRENCY_PROFIT);
   ok=ok && WriteSymbolString(handle,"currency_margin",SYMBOL_CURRENCY_MARGIN);
   ok=ok && WriteSymbolInteger(handle,"swap_mode",SYMBOL_SWAP_MODE);
   ok=ok && WriteSymbolDouble(handle,"swap_long",SYMBOL_SWAP_LONG);
   ok=ok && WriteSymbolDouble(handle,"swap_short",SYMBOL_SWAP_SHORT);
   ok=ok && WriteSymbolInteger(handle,"swap_rollover3days",SYMBOL_SWAP_ROLLOVER3DAYS);
   ok=ok && WriteSymbolInteger(handle,"trade_mode",SYMBOL_TRADE_MODE);
   ok=ok && WriteUnsupportedSpec(handle,"filling_mode","integer");
   ok=ok && WriteUnsupportedSpec(handle,"expiration_mode","integer");
   ok=ok && WriteSymbolInteger(handle,"stops_level",SYMBOL_TRADE_STOPS_LEVEL);
   ok=ok && WriteSymbolInteger(handle,"freeze_level",SYMBOL_TRADE_FREEZE_LEVEL);

   if(finalized)
     {
      long requested_from_msc=(first_timestamp/86400000)*86400000;
      long requested_to_msc=requested_from_msc+86400000;
      ok=ok && WriteSpecRow(handle,"requested_from_utc","datetime",
                            FormatUtcMilliseconds(requested_from_msc),true,0);
      ok=ok && WriteSpecRow(handle,"requested_to_exclusive_utc","datetime",
                            FormatUtcMilliseconds(requested_to_msc),true,0);
      ok=ok && WriteSpecRow(handle,"tick_count","integer",
                            IntegerToString(row_count),true,0);
      ok=ok && WriteSpecRow(handle,"invalid_bid_ask_count","integer",
                            IntegerToString(invalid_quote_count),true,0);
      ok=ok && WriteSpecRow(handle,"inverted_spread_count","integer",
                            IntegerToString(inverted_spread_count),true,0);
      // The collector assigns a strictly increasing receipt timestamp to every
      // retained row, so the finalized canonical file has no duplicate ms.
      ok=ok && WriteSpecRow(handle,"duplicate_millisecond_count","integer","0",true,0);
      ok=ok && WriteSpecRow(handle,"first_tick_utc","datetime",
                            FormatUtcMilliseconds(first_timestamp),true,0);
      ok=ok && WriteSpecRow(handle,"last_tick_utc","datetime",
                            FormatUtcMilliseconds(last_timestamp),true,0);
     }
   else
     {
      // A live UTC day has no final range or aggregate counts. Keep the schema
      // exact, but advertise incomplete values instead of manufacturing them.
      ok=ok && WriteUnavailableSpec(handle,"requested_from_utc","datetime");
      ok=ok && WriteUnavailableSpec(handle,"requested_to_exclusive_utc","datetime");
      ok=ok && WriteUnavailableSpec(handle,"tick_count","integer");
      ok=ok && WriteUnavailableSpec(handle,"invalid_bid_ask_count","integer");
      ok=ok && WriteUnavailableSpec(handle,"inverted_spread_count","integer");
      ok=ok && WriteUnavailableSpec(handle,"duplicate_millisecond_count","integer");
      ok=ok && WriteUnavailableSpec(handle,"first_tick_utc","datetime");
      ok=ok && WriteUnavailableSpec(handle,"last_tick_utc","datetime");
     }
   ok=ok && WriteSpecRow(handle,"terminal_build","integer",
                         IntegerToString(TerminalInfoInteger(TERMINAL_BUILD)),true,0);

   FileFlush(handle);
   FileClose(handle);
   if(!ok)
      return(false);
   return(true);
  }

//+------------------------------------------------------------------+
//| Daily rotation and exclusive writer lock                         |
//+------------------------------------------------------------------+
bool AcquireCollectorLock()
  {
   string path=g_output_directory+"\\"+g_prefix+"_"+g_source_token+"_"+g_symbol_token+
                "_collector.lock";
   int flags=FILE_READ|FILE_WRITE|FILE_BIN|FILE_ANSI;
   if(InpUseCommonFolder)
      flags|=FILE_COMMON;
   ResetLastError();
   g_lock_handle=FileOpen(path,flags);
   if(g_lock_handle==INVALID_HANDLE)
     {
      PrintFormat("Collector lock is unavailable for '%s'. Another collector may "
                  "already be running. Error %d",g_symbol,GetLastError());
      return(false);
     }
   if(!FileSeek(g_lock_handle,0,SEEK_SET) ||
      !WriteText(g_lock_handle,
                 "symbol="+g_symbol+" chart_id="+IntegerToString(ChartID())+
                 " started_utc="+FormatUtcMilliseconds((long)TimeGMT()*1000)+"\r\n"))
     {
      PrintFormat("Unable to initialize collector lock '%s'. Error %d",
                  path,GetLastError());
      FileClose(g_lock_handle);
      g_lock_handle=INVALID_HANDLE;
      return(false);
     }
   FileFlush(g_lock_handle);
   return(true);
  }

void CloseTickFile()
  {
   if(g_tick_handle!=INVALID_HANDLE)
     {
      FileFlush(g_tick_handle);
      FileClose(g_tick_handle);
      g_tick_handle=INVALID_HANDLE;
     }
  }

bool RepairInterruptedPublication()
  {
   bool tick_final=FileIsExist(g_tick_final_path,FileLocationFlag());
   bool tick_partial=FileIsExist(g_tick_path,FileLocationFlag());
   bool spec_final=FileIsExist(g_spec_final_path,FileLocationFlag());
   bool spec_partial=FileIsExist(g_spec_partial_path,FileLocationFlag());

   // Finalization publishes spec first and tick last. A crash in that narrow
   // window leaves exactly final spec + partial tick. Roll back to resumable
   // state before validation; never guess through any other mixed state.
   if(spec_final && !tick_final && tick_partial)
     {
      if(spec_partial)
        {
         Print("Both final and partial symbol specs exist; manual quarantine required.");
         return(false);
        }
      if(!MoveNew(g_spec_final_path,g_spec_partial_path))
         return(false);
      Print("Recovered interrupted publication by returning symbol spec to .partial.");
      return(true);
     }
   if(tick_final && !spec_final)
     {
      Print("Final tick exists without final symbol spec; manual quarantine required.");
      return(false);
     }
   if(spec_final && !tick_final && !tick_partial)
     {
      Print("Final symbol spec exists without tick data; manual quarantine required.");
      return(false);
     }
   return(true);
  }

bool OpenUtcDay(const string day)
  {
   string base=g_prefix+"_"+g_source_token+"_"+g_symbol_token+"_"+day;
   g_tick_final_path=g_output_directory+"\\"+base+"_ticks.csv";
   g_tick_path=g_tick_final_path+".partial";
   g_spec_final_path=g_output_directory+"\\"+base+"_symbol_spec.csv";
   g_spec_partial_path=g_spec_final_path+".partial";

   if(!RepairInterruptedPublication())
      return(false);
   if(FileIsExist(g_tick_final_path,FileLocationFlag()))
     {
      PrintFormat("Final tick file already exists; refusing append: '%s'",
                  g_tick_final_path);
      return(false);
     }
   bool exists=FileIsExist(g_tick_path,FileLocationFlag());

   long last_timestamp=-1;
   double last_bid=0.0;
   double last_ask=0.0;
   bool has_previous=false;
   long row_count=0;
   long first_timestamp=-1;
   long invalid_quote_count=0;
   long inverted_spread_count=0;

   if(exists)
     {
      if(!InpResumeExisting)
        {
         PrintFormat("Active tick file already exists and resume is disabled: '%s'",
                     g_tick_path);
         return(false);
        }
      if(!RecoverTickFile(g_tick_path,day,last_timestamp,last_bid,last_ask,
                          has_previous,row_count,first_timestamp,
                          invalid_quote_count,inverted_spread_count))
         return(false);
      if(FileIsExist(g_spec_partial_path,FileLocationFlag()))
        {
         if(!ValidateActiveSpecIdentity(g_spec_partial_path,day))
            return(false);
        }
      else if(row_count>0)
        {
         Print("Active ticks exist without their source-binding symbol spec; append refused.");
         return(false);
        }
     }
   else if(!CreateNewTickFile(g_tick_path,day))
      return(false);

   long wall_floor=(long)TimeGMT()*1000;
   if(last_timestamp>wall_floor+(long)InpMaxResumeClockSkewMs)
     {
      PrintFormat("Resume refused: last timestamp %I64d is more than %d ms ahead "
                  "of the current UTC wall clock %I64d.",
                  last_timestamp,InpMaxResumeClockSkewMs,wall_floor);
      return(false);
     }

   if(!WriteSymbolSpecSnapshot(day,false,row_count,first_timestamp,last_timestamp,
                               invalid_quote_count,inverted_spread_count))
      return(false);

   int handle=OpenTextForAppend(g_tick_path);
   if(handle==INVALID_HANDLE)
     {
      PrintFormat("Unable to acquire exclusive append access to '%s'. Error %d",
                  g_tick_path,GetLastError());
      return(false);
     }
   if(FileSize(handle)>(ulong)InpMaxFileBytes)
     {
      PrintFormat("Tick file exceeds InpMaxFileBytes: '%s'",g_tick_path);
      FileClose(handle);
      return(false);
     }

   g_tick_handle=handle;
   g_current_day=day;
   g_last_timestamp_msc=last_timestamp;
   g_previous_bid=last_bid;
   g_previous_ask=last_ask;
   g_has_previous=has_previous;
   g_file_row_count=row_count;
   g_file_first_timestamp=first_timestamp;
   g_file_invalid_quotes=invalid_quote_count;
   g_file_inverted_spreads=inverted_spread_count;
   g_rows_since_flush=0;

   PrintFormat("Collecting %s Bid/Ask into '%s' (resume_rows_present=%s)",
               g_symbol,g_tick_path,(has_previous ? "true" : "false"));
   return(true);
  }

bool FinalizeCurrentUtcDay()
  {
   if(StringLen(g_current_day)==0)
      return(true);

   CloseTickFile();
   if(g_file_row_count==0)
     {
      PrintFormat("UTC day %s contained no ticks; leaving header-only partial files.",
                  g_current_day);
      g_current_day="";
      g_tick_path="";
      g_tick_final_path="";
      g_spec_partial_path="";
      g_spec_final_path="";
      g_last_timestamp_msc=-1;
      g_has_previous=false;
      g_file_row_count=0;
      g_file_first_timestamp=-1;
      g_file_invalid_quotes=0;
      g_file_inverted_spreads=0;
      return(true);
     }

   if(FileIsExist(g_tick_final_path,FileLocationFlag()))
     {
      PrintFormat("Final tick file appeared during finalization: '%s'",
                  g_tick_final_path);
      return(false);
     }
   if(!WriteSymbolSpecSnapshot(g_current_day,true,g_file_row_count,
                               g_file_first_timestamp,
                               g_last_timestamp_msc,g_file_invalid_quotes,
                               g_file_inverted_spreads))
      return(false);

   // The final tick filename is the publication/commit marker. Publish the
   // closed spec first; downstream must require both final files.
   if(!MoveNew(g_spec_partial_path,g_spec_final_path))
      return(false);
   if(!MoveNew(g_tick_path,g_tick_final_path))
     {
      if(!MoveNew(g_spec_final_path,g_spec_partial_path))
         Print("WARNING: failed to roll the symbol spec back to .partial.");
      return(false);
     }

   PrintFormat("Finalized UTC day %s: rows=%I64d first=%s last=%s invalid=%I64d inverted=%I64d",
               g_current_day,g_file_row_count,
               FormatUtcMilliseconds(g_file_first_timestamp),
               FormatUtcMilliseconds(g_last_timestamp_msc),g_file_invalid_quotes,
               g_file_inverted_spreads);
   g_current_day="";
   g_tick_path="";
   g_tick_final_path="";
   g_spec_partial_path="";
   g_spec_final_path="";
   g_last_timestamp_msc=-1;
   g_has_previous=false;
   g_file_row_count=0;
   g_file_first_timestamp=-1;
   g_file_invalid_quotes=0;
   g_file_inverted_spreads=0;
   return(true);
  }

bool FinalizeStaleUtcDays()
  {
   if(InpStaleFinalizeLookbackDays==0)
      return(true);
   long now_msc=(long)TimeGMT()*1000;
   long today_start_msc=(now_msc/86400000)*86400000;
   for(int offset=InpStaleFinalizeLookbackDays;offset>=1;offset--)
     {
      string day=UtcDayTokenFromMilliseconds(today_start_msc-
                                              (long)offset*86400000);
      string base=g_prefix+"_"+g_source_token+"_"+g_symbol_token+"_"+day;
      string active_path=g_output_directory+"\\"+base+"_ticks.csv.partial";
      string final_path=g_output_directory+"\\"+base+"_ticks.csv";
      string spec_active=g_output_directory+"\\"+base+"_symbol_spec.csv.partial";
      string spec_final=g_output_directory+"\\"+base+"_symbol_spec.csv";
      bool has_active=FileIsExist(active_path,FileLocationFlag());
      bool has_final=FileIsExist(final_path,FileLocationFlag());
      bool has_spec_active=FileIsExist(spec_active,FileLocationFlag());
      bool has_spec_final=FileIsExist(spec_final,FileLocationFlag());
      if(has_final && has_spec_final && !has_active && !has_spec_active)
         continue;
      if(!has_active)
        {
         if(has_final || has_spec_active || has_spec_final)
           {
            PrintFormat("Incomplete/mixed publication state found for stale UTC day %s.",day);
            return(false);
           }
         continue;
        }
      PrintFormat("Found stale active UTC day %s; validating and finalizing it.",day);
      if(!OpenUtcDay(day) || !FinalizeCurrentUtcDay())
         return(false);
     }
   return(true);
  }

bool EnsureUtcDay(const string day)
  {
   if(StringLen(day)==0)
     {
      Print("Unable to obtain a valid UTC day.");
      return(false);
     }
   if(g_current_day==day)
      return(true);
   if(StringLen(g_current_day)>0 && StringCompare(day,g_current_day)<0)
     {
      PrintFormat("UTC day moved backwards (%s -> %s). Collection stopped to "
                  "protect chronological ordering.",g_current_day,day);
      return(false);
     }
   if(StringLen(g_current_day)>0 && !FinalizeCurrentUtcDay())
      return(false);
   return(OpenUtcDay(day));
  }

bool EnsureCurrentUtcDay()
  {
   string day=CurrentUtcDayToken();
   if(StringLen(day)==0)
     {
      Print("Unable to obtain a valid UTC day from TimeGMT().");
      return(false);
     }
   return(EnsureUtcDay(day));
  }

void FailClosed(const string reason)
  {
   if(g_fatal)
      return;
   g_fatal=true;
   Print("COLLECTOR STOPPED: "+reason);
   CloseTickFile();
   ExpertRemove();
  }

//+------------------------------------------------------------------+
//| Expert Advisor lifecycle                                         |
//+------------------------------------------------------------------+
int OnInit()
  {
   if(IsTesting() && !InpAllowStrategyTester)
     {
      Print("Strategy Tester collection is disabled. This collector is for live/demo "
            "terminal ticks only.");
      return(INIT_FAILED);
     }
   if(InpFlushEveryTicks<1 || InpMaxRecoveryRows<1 || InpMaxFileBytes<1024 ||
      InpMaxResumeClockSkewMs<0 || InpStaleFinalizeLookbackDays<0 ||
      InpStaleFinalizeLookbackDays>3650)
     {
      Print("Invalid collector safety settings.");
      return(INIT_PARAMETERS_INCORRECT);
     }
   if(!NormalizeOutputDirectory(InpOutputDirectory,g_output_directory))
     {
      Print("InpOutputDirectory must be a safe relative sandbox path without '..'.");
      return(INIT_PARAMETERS_INCORRECT);
     }

   g_symbol=Symbol();
   g_symbol_token=SafeFileToken(g_symbol);
   g_prefix=SafeFileToken(InpFilePrefix);
   if(StringLen(AccountCompany())==0 || StringLen(AccountServer())==0)
     {
      Print("Broker company/server identity is unavailable; collection refused to prevent source mixing.");
      return(INIT_FAILED);
     }
   g_source_token=CurrentSourceToken();
   long symbol_digits=0;
   ResetLastError();
   if(!SymbolInfoInteger(g_symbol,SYMBOL_DIGITS,symbol_digits) ||
      symbol_digits<0 || symbol_digits>16)
     {
      PrintFormat("Unable to obtain valid SYMBOL_DIGITS for %s. Error %d",
                  g_symbol,GetLastError());
      return(INIT_FAILED);
     }
   g_digits=(int)symbol_digits;

   ResetReceiptClock();
   if(g_clock_anchor_gmt<=0)
     {
      Print("TimeGMT() is unavailable. Check the operating-system clock.");
      return(INIT_FAILED);
     }
   if(!AcquireCollectorLock())
      return(INIT_FAILED);
   if(!FinalizeStaleUtcDays())
     {
      FileClose(g_lock_handle);
      g_lock_handle=INVALID_HANDLE;
      return(INIT_FAILED);
     }
   if(!EnsureCurrentUtcDay())
     {
      FileClose(g_lock_handle);
      g_lock_handle=INVALID_HANDLE;
      return(INIT_FAILED);
     }
   ResetLastError();
   if(!EventSetTimer(1))
     {
      PrintFormat("EventSetTimer failed. Error %d",GetLastError());
      CloseTickFile();
      FileClose(g_lock_handle);
      g_lock_handle=INVALID_HANDLE;
      return(INIT_FAILED);
     }

   Print("READ-ONLY MODE: no order or position API is present in this EA.");
   return(INIT_SUCCEEDED);
  }

void OnTick()
  {
   if(g_fatal || g_tick_handle==INVALID_HANDLE)
      return;

   MqlTick tick={};
   ResetLastError();
   if(!SymbolInfoTick(g_symbol,tick))
     {
      FailClosed("SymbolInfoTick failed with error "+IntegerToString(GetLastError()));
      return;
     }

   long timestamp_msc=NextReceiptTimestampMilliseconds();
   if(timestamp_msc<0)
     {
      FailClosed("UTC wall clock is unavailable or moved backwards beyond the safety limit.");
      return;
     }
   string tick_day=UtcDayTokenFromMilliseconds(timestamp_msc);
   if(!EnsureUtcDay(tick_day))
     {
      FailClosed("UTC day rotation or clock validation failed.");
      return;
     }

   // Opening a pre-existing next-day file can restore a timestamp that is
   // newer than the pre-rotation candidate. Preserve strict ordering.
   if(timestamp_msc<=g_last_timestamp_msc)
      timestamp_msc=g_last_timestamp_msc+1;
   string adjusted_day=UtcDayTokenFromMilliseconds(timestamp_msc);
   if(adjusted_day!=g_current_day && !EnsureUtcDay(adjusted_day))
     {
      FailClosed("adjusted receipt timestamp crossed an unsafe UTC-day boundary.");
      return;
     }
   if(timestamp_msc<=g_last_timestamp_msc)
      timestamp_msc=g_last_timestamp_msc+1;
   if(UtcDayTokenFromMilliseconds(timestamp_msc)!=g_current_day)
     {
      FailClosed("unable to preserve timestamp order inside the selected UTC-day file.");
      return;
     }
   int flags=0;
   if(!g_has_previous || tick.bid!=g_previous_bid)
      flags|=SYNTHETIC_TICK_FLAG_BID;
   if(!g_has_previous || tick.ask!=g_previous_ask)
      flags|=SYNTHETIC_TICK_FLAG_ASK;

   if(!WriteText(g_tick_handle,TickRow(timestamp_msc,tick.bid,tick.ask,flags)))
     {
      FailClosed("tick CSV write failed; the existing file is left for recovery.");
      return;
     }

   g_last_timestamp_msc=timestamp_msc;
   g_previous_bid=tick.bid;
   g_previous_ask=tick.ask;
   g_has_previous=true;
   if(g_file_row_count==0)
      g_file_first_timestamp=timestamp_msc;
   g_file_row_count++;
   if(tick.bid<=0.0 || tick.ask<=0.0)
      g_file_invalid_quotes++;
   if(tick.ask<tick.bid)
      g_file_inverted_spreads++;
   if(tick.bid<=0.0 || tick.ask<=0.0 || tick.ask<tick.bid)
      g_invalid_quotes++;
   g_rows_since_flush++;
   g_session_rows++;

   if(g_rows_since_flush>=InpFlushEveryTicks)
     {
      FileFlush(g_tick_handle);
      g_rows_since_flush=0;
      if(FileTell(g_tick_handle)>(ulong)InpMaxFileBytes)
        {
         FailClosed("InpMaxFileBytes reached; rotate/archive the completed UTC-day file.");
         return;
        }
     }
  }

void OnTimer()
  {
   if(!g_fatal && g_tick_handle!=INVALID_HANDLE && g_rows_since_flush>0)
     {
      FileFlush(g_tick_handle);
      g_rows_since_flush=0;
      if(FileTell(g_tick_handle)>(ulong)InpMaxFileBytes)
         FailClosed("InpMaxFileBytes reached; rotate/archive the completed UTC-day file.");
     }
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   CloseTickFile();
   if(g_lock_handle!=INVALID_HANDLE)
     {
      FileClose(g_lock_handle);
      g_lock_handle=INVALID_HANDLE;
     }
   PrintFormat("Collector deinitialized: reason=%d session_rows=%I64d invalid_quotes=%I64d",
               reason,g_session_rows,g_invalid_quotes);
  }
