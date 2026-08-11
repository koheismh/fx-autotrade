//+------------------------------------------------------------------+
//|                                          ExportBidAskTicks.mq5   |
//| Phase 2 raw-data exporter for the fx-autotrade research pipeline |
//+------------------------------------------------------------------+
#property copyright "fx-autotrade project"
#property link      "https://www.mql5.com/en/docs/series/copyticksrange"
#property version   "1.00"
#property script_show_inputs

input string InpSymbol             = "";                    // Empty = chart symbol
input string InpUtcFrom            = "2026.01.01 00:00:00"; // Inclusive UTC
input string InpUtcToExclusive     = "2026.01.02 00:00:00"; // Exclusive UTC
input string InpOutputDirectory    = "fx-autotrade\\raw";   // Relative to the MT5 file sandbox
input string InpFilePrefix         = "mt5";
input bool   InpUseCommonFolder    = true;                  // Terminal/Common/Files
input bool   InpOverwrite          = false;
input int    InpChunkHours         = 6;
input int    InpCopyRetries        = 3;
input int    InpMaxRangeDays       = 1;
input long   InpMaxTicks           = 500000;

const string EXPORTER_VERSION = "1.0.0";
const string SPEC_SCHEMA_VERSION = "2";

struct TickStats
  {
   long total;
   long invalid_bid_ask;
   long inverted_spread;
   long duplicate_millisecond;
   long first_time_msc;
   long last_time_msc;
  };

//+------------------------------------------------------------------+
//| Return true only for the canonical UTC input format.             |
//+------------------------------------------------------------------+
bool IsDigitAt(const string text,const int index)
  {
   int value=StringGetCharacter(text,index);
   return(value>=48 && value<=57);
  }

bool ParseCanonicalUtc(const string text,datetime &result)
  {
   if(StringLen(text)!=19)
      return(false);

   if(StringSubstr(text,4,1)!="." || StringSubstr(text,7,1)!="." ||
      StringSubstr(text,10,1)!=" ")
      return(false);

   // Keep the delimiter test separate to avoid accepting StringToTime's
   // intentionally permissive normalization.
   if(StringSubstr(text,13,1)!=":" || StringSubstr(text,16,1)!=":")
      return(false);

   for(int i=0;i<19;i++)
     {
      if(i==4 || i==7 || i==10 || i==13 || i==16)
         continue;
      if(!IsDigitAt(text,i))
         return(false);
     }

   MqlDateTime value={};
   value.year=(int)StringToInteger(StringSubstr(text,0,4));
   value.mon =(int)StringToInteger(StringSubstr(text,5,2));
   value.day =(int)StringToInteger(StringSubstr(text,8,2));
   value.hour=(int)StringToInteger(StringSubstr(text,11,2));
   value.min =(int)StringToInteger(StringSubstr(text,14,2));
   value.sec =(int)StringToInteger(StringSubstr(text,17,2));

   if(value.year<1970 || value.year>3000 || value.mon<1 || value.mon>12 ||
      value.day<1 || value.day>31 || value.hour<0 || value.hour>23 ||
      value.min<0 || value.min>59 || value.sec<0 || value.sec>59)
      return(false);

   datetime parsed=StructToTime(value);
   MqlDateTime checked={};
   if(!TimeToStruct(parsed,checked))
      return(false);

   if(checked.year!=value.year || checked.mon!=value.mon ||
      checked.day!=value.day || checked.hour!=value.hour ||
      checked.min!=value.min || checked.sec!=value.sec)
      return(false);

   result=parsed;
   return(true);
  }

//+------------------------------------------------------------------+
//| Format epoch milliseconds as an ISO 8601 UTC timestamp.          |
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

//+------------------------------------------------------------------+
//| Restrict output paths to a relative path in the MT5 sandbox.     |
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
      StringFind(normalized,">")>=0 || StringFind(normalized,"|")>=0)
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
   return(StringLen(result)>0 ? result : "export");
  }

string CompactTimeToken(const string canonical_utc)
  {
   string result=canonical_utc;
   StringReplace(result,".","");
   StringReplace(result,":","");
   StringReplace(result," ","T");
   return(result+"Z");
  }

//+------------------------------------------------------------------+
//| RFC 4180-compatible text rows written through the MT5 sandbox.   |
//+------------------------------------------------------------------+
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

int OpenCsvPartial(const string path)
  {
   int flags=FILE_WRITE|FILE_CSV|FILE_ANSI|FILE_SHARE_READ;
   if(InpUseCommonFolder)
      flags|=FILE_COMMON;

   ResetLastError();
   int handle=FileOpen(path,flags,(short)0,CP_UTF8);
   if(handle==INVALID_HANDLE)
      PrintFormat("FileOpen failed for '%s'. Error %d",path,GetLastError());
   return(handle);
  }

bool CommitPartial(const string partial_path,const string final_path)
  {
   int location=(InpUseCommonFolder ? FILE_COMMON : 0);
   int mode=location;
   if(InpOverwrite)
      mode|=FILE_REWRITE;

   ResetLastError();
   if(!FileMove(partial_path,location,final_path,mode))
     {
      PrintFormat("FileMove failed: '%s' -> '%s'. Error %d",
                  partial_path,final_path,GetLastError());
      return(false);
     }
   return(true);
  }

bool FinalOutputExists(const string path)
  {
   return(FileIsExist(path,(InpUseCommonFolder ? FILE_COMMON : 0)));
  }

void RestoreMarketWatchSelection(const string symbol,const bool initially_selected)
  {
   if(initially_selected)
      return;

   ResetLastError();
   if(!SymbolSelect(symbol,false))
      PrintFormat("Unable to restore the original Market Watch selection for '%s'. "
                  "Error %d",symbol,GetLastError());
  }

//+------------------------------------------------------------------+
//| Copy one closed millisecond interval. Partial results on an MT5  |
//| history error are discarded and the whole interval is retried.  |
//+------------------------------------------------------------------+
int CopyTickChunk(const string symbol,const ulong from_msc,
                  const ulong to_msc,MqlTick &ticks[])
  {
   for(int attempt=1;attempt<=InpCopyRetries;attempt++)
     {
      ArrayFree(ticks);
      ResetLastError();
      int copied=CopyTicksRange(symbol,ticks,COPY_TICKS_ALL,from_msc,to_msc);
      int error=GetLastError();

      if(copied>=0 && error==0)
         return(copied);

      PrintFormat("CopyTicksRange attempt %d/%d failed or was partial "
                  "for [%I64u, %I64u]. copied=%d error=%d",
                  attempt,InpCopyRetries,from_msc,to_msc,copied,error);
      if(attempt<InpCopyRetries)
         Sleep(1000);
     }

   ArrayFree(ticks);
   return(-1);
  }

string TickCsvRow(const MqlTick &tick,const int digits)
  {
   return(IntegerToString(tick.time_msc)+","+
          FormatUtcMilliseconds(tick.time_msc)+","+
          DoubleToString(tick.bid,digits)+","+
          DoubleToString(tick.ask,digits)+","+
          IntegerToString((long)tick.flags)+"\r\n");
  }

bool ExportTicks(const int handle,const string symbol,const int digits,
                 const ulong from_msc,const ulong to_exclusive_msc,
                 const string export_id,TickStats &stats)
  {
   stats.total=0;
   stats.invalid_bid_ask=0;
   stats.inverted_spread=0;
   stats.duplicate_millisecond=0;
   stats.first_time_msc=-1;
   stats.last_time_msc=-1;

   if(!WriteText(handle,"fx_autotrade_export_id,"+export_id+"\r\n") ||
      !WriteText(handle,"timestamp_msc,timestamp_utc,bid,ask,flags\r\n"))
      return(false);

   ulong chunk_width=(ulong)InpChunkHours*60*60*1000;
   ulong cursor=from_msc;

   while(cursor<to_exclusive_msc)
     {
      if(IsStopped())
        {
         Print("Export stopped by the user; the .partial file is retained.");
         return(false);
        }

      ulong chunk_exclusive=cursor+chunk_width;
      if(chunk_exclusive<cursor || chunk_exclusive>to_exclusive_msc)
         chunk_exclusive=to_exclusive_msc;
      ulong chunk_last=chunk_exclusive-1;

      MqlTick ticks[];
      int copied=CopyTickChunk(symbol,cursor,chunk_last,ticks);
      if(copied<0)
         return(false);

      if(stats.total>InpMaxTicks-(long)copied)
        {
         PrintFormat("Tick safety limit exceeded (%I64d). Increase InpMaxTicks "
                     "explicitly if the requested range is intentional.",InpMaxTicks);
         ArrayFree(ticks);
         return(false);
        }

      string buffer="";
      for(int i=0;i<copied;i++)
        {
         long current=ticks[i].time_msc;
         if(current<0 || (ulong)current<cursor || (ulong)current>chunk_last)
           {
            PrintFormat("Out-of-range tick returned at array index %d: %I64d",i,current);
            ArrayFree(ticks);
            return(false);
           }
         if(stats.last_time_msc>current)
           {
            PrintFormat("Non-monotonic tick history: previous=%I64d current=%I64d",
                        stats.last_time_msc,current);
            ArrayFree(ticks);
            return(false);
           }

         if(stats.total==0)
            stats.first_time_msc=current;
         if(stats.last_time_msc==current)
            stats.duplicate_millisecond++;
         if(ticks[i].bid<=0.0 || ticks[i].ask<=0.0)
            stats.invalid_bid_ask++;
         if(ticks[i].ask<ticks[i].bid)
            stats.inverted_spread++;

         buffer+=TickCsvRow(ticks[i],digits);
         stats.total++;
         stats.last_time_msc=current;

         if((i%2000)==1999)
           {
            if(!WriteText(handle,buffer))
              {
               ArrayFree(ticks);
               return(false);
              }
            buffer="";
           }
        }

      if(StringLen(buffer)>0 && !WriteText(handle,buffer))
        {
         ArrayFree(ticks);
         return(false);
        }

      FileFlush(handle);
      PrintFormat("Exported through %s: chunk=%d total=%I64d",
                  FormatUtcMilliseconds((long)chunk_last),copied,stats.total);
      ArrayFree(ticks);
      cursor=chunk_exclusive;
     }

   if(stats.total==0)
     {
      Print("The requested range returned no ticks. The .partial file is retained. "
            "Empty exports cannot satisfy the Phase 2 dataset contract.");
      return(false);
     }

   return(true);
  }

//+------------------------------------------------------------------+
//| Symbol-spec CSV helpers. Every requested broker property has an  |
//| explicit status and error_code, so zero and unavailable differ.  |
//+------------------------------------------------------------------+
bool WriteSpecRow(const int handle,const string key,const string type,
                  const string value,const bool ok,const int error_code)
  {
   string row=CsvEscape(key)+","+CsvEscape(type)+","+CsvEscape(value)+","+
              (ok ? "ok" : "error")+","+
              IntegerToString(ok ? 0 : error_code)+"\r\n";
   return(WriteText(handle,row));
  }

bool WriteSymbolDouble(const int handle,const string symbol,const string key,
                       const ENUM_SYMBOL_INFO_DOUBLE property)
  {
   double value=0.0;
   ResetLastError();
   bool ok=SymbolInfoDouble(symbol,property,value);
   int error=(ok ? 0 : GetLastError());
   return(WriteSpecRow(handle,key,"double",ok ? DoubleToString(value,16) : "",
                       ok,error));
  }

bool WriteSymbolInteger(const int handle,const string symbol,const string key,
                        const ENUM_SYMBOL_INFO_INTEGER property)
  {
   long value=0;
   ResetLastError();
   bool ok=SymbolInfoInteger(symbol,property,value);
   int error=(ok ? 0 : GetLastError());
   return(WriteSpecRow(handle,key,"integer",ok ? IntegerToString(value) : "",
                       ok,error));
  }

bool WriteSymbolString(const int handle,const string symbol,const string key,
                       const ENUM_SYMBOL_INFO_STRING property)
  {
   string value="";
   ResetLastError();
   bool ok=SymbolInfoString(symbol,property,value);
   int error=(ok ? 0 : GetLastError());
   return(WriteSpecRow(handle,key,"string",ok ? value : "",ok,error));
  }

bool ExportSymbolSpec(const string partial_path,const string symbol,
                      const string requested_from,const string requested_to,
                      const string export_id,const TickStats &stats)
  {
   int handle=OpenCsvPartial(partial_path);
   if(handle==INVALID_HANDLE)
      return(false);

   bool ok=WriteText(handle,"key,type,value,status,error_code\r\n");
   ResetLastError();
   datetime captured=TimeGMT();
   int captured_error=GetLastError();
   ResetLastError();
   string broker_company=AccountInfoString(ACCOUNT_COMPANY);
   int company_error=GetLastError();
   ResetLastError();
   string server=AccountInfoString(ACCOUNT_SERVER);
   int server_error=GetLastError();

   ok=ok && WriteSpecRow(handle,"schema_version","string",SPEC_SCHEMA_VERSION,true,0);
   ok=ok && WriteSpecRow(handle,"exporter_version","string",EXPORTER_VERSION,true,0);
   ok=ok && WriteSpecRow(handle,"export_id","string",export_id,true,0);
   ok=ok && WriteSpecRow(handle,"captured_at_utc","datetime",
                         captured>0 ? FormatUtcMilliseconds((long)captured*1000) : "",
                         captured>0,captured_error);
   ok=ok && WriteSpecRow(handle,"broker_company","string",
                         broker_company,StringLen(broker_company)>0,company_error);
   ok=ok && WriteSpecRow(handle,"server","string",
                         server,StringLen(server)>0,server_error);
   ok=ok && WriteSpecRow(handle,"symbol","string",symbol,true,0);

   ok=ok && WriteSymbolInteger(handle,symbol,"digits",SYMBOL_DIGITS);
   ok=ok && WriteSymbolDouble(handle,symbol,"point",SYMBOL_POINT);
   ok=ok && WriteSymbolDouble(handle,symbol,"tick_size",SYMBOL_TRADE_TICK_SIZE);
   ok=ok && WriteSymbolDouble(handle,symbol,"tick_value",SYMBOL_TRADE_TICK_VALUE);
   ok=ok && WriteSymbolDouble(handle,symbol,"tick_value_profit",SYMBOL_TRADE_TICK_VALUE_PROFIT);
   ok=ok && WriteSymbolDouble(handle,symbol,"tick_value_loss",SYMBOL_TRADE_TICK_VALUE_LOSS);
   ok=ok && WriteSymbolDouble(handle,symbol,"contract_size",SYMBOL_TRADE_CONTRACT_SIZE);
   ok=ok && WriteSymbolDouble(handle,symbol,"volume_min",SYMBOL_VOLUME_MIN);
   ok=ok && WriteSymbolDouble(handle,symbol,"volume_step",SYMBOL_VOLUME_STEP);
   ok=ok && WriteSymbolDouble(handle,symbol,"volume_max",SYMBOL_VOLUME_MAX);
   ok=ok && WriteSymbolDouble(handle,symbol,"margin_initial",SYMBOL_MARGIN_INITIAL);
   ok=ok && WriteSymbolDouble(handle,symbol,"margin_maintenance",SYMBOL_MARGIN_MAINTENANCE);
   ok=ok && WriteSymbolString(handle,symbol,"currency_base",SYMBOL_CURRENCY_BASE);
   ok=ok && WriteSymbolString(handle,symbol,"currency_profit",SYMBOL_CURRENCY_PROFIT);
   ok=ok && WriteSymbolString(handle,symbol,"currency_margin",SYMBOL_CURRENCY_MARGIN);
   ok=ok && WriteSymbolInteger(handle,symbol,"swap_mode",SYMBOL_SWAP_MODE);
   ok=ok && WriteSymbolDouble(handle,symbol,"swap_long",SYMBOL_SWAP_LONG);
   ok=ok && WriteSymbolDouble(handle,symbol,"swap_short",SYMBOL_SWAP_SHORT);
   ok=ok && WriteSymbolInteger(handle,symbol,"swap_rollover3days",SYMBOL_SWAP_ROLLOVER3DAYS);
   ok=ok && WriteSymbolInteger(handle,symbol,"trade_mode",SYMBOL_TRADE_MODE);
   ok=ok && WriteSymbolInteger(handle,symbol,"filling_mode",SYMBOL_FILLING_MODE);
   ok=ok && WriteSymbolInteger(handle,symbol,"expiration_mode",SYMBOL_EXPIRATION_MODE);
   ok=ok && WriteSymbolInteger(handle,symbol,"stops_level",SYMBOL_TRADE_STOPS_LEVEL);
   ok=ok && WriteSymbolInteger(handle,symbol,"freeze_level",SYMBOL_TRADE_FREEZE_LEVEL);

   ok=ok && WriteSpecRow(handle,"requested_from_utc","datetime",requested_from,true,0);
   ok=ok && WriteSpecRow(handle,"requested_to_exclusive_utc","datetime",requested_to,true,0);
   ok=ok && WriteSpecRow(handle,"tick_count","integer",IntegerToString(stats.total),true,0);
   ok=ok && WriteSpecRow(handle,"invalid_bid_ask_count","integer",
                         IntegerToString(stats.invalid_bid_ask),true,0);
   ok=ok && WriteSpecRow(handle,"inverted_spread_count","integer",
                         IntegerToString(stats.inverted_spread),true,0);
   ok=ok && WriteSpecRow(handle,"duplicate_millisecond_count","integer",
                         IntegerToString(stats.duplicate_millisecond),true,0);
   ok=ok && WriteSpecRow(handle,"first_tick_utc","datetime",
                         stats.first_time_msc>=0 ? FormatUtcMilliseconds(stats.first_time_msc) : "",
                         true,0);
   ok=ok && WriteSpecRow(handle,"last_tick_utc","datetime",
                         stats.last_time_msc>=0 ? FormatUtcMilliseconds(stats.last_time_msc) : "",
                         true,0);
   ok=ok && WriteSpecRow(handle,"terminal_build","integer",
                         IntegerToString(TerminalInfoInteger(TERMINAL_BUILD)),true,0);

   FileFlush(handle);
   FileClose(handle);
   return(ok);
  }

//+------------------------------------------------------------------+
//| Main script entry point.                                         |
//+------------------------------------------------------------------+
void OnStart()
  {
   datetime from_utc=0;
   datetime to_utc=0;
   if(!ParseCanonicalUtc(InpUtcFrom,from_utc) ||
      !ParseCanonicalUtc(InpUtcToExclusive,to_utc))
     {
      Print("UTC inputs must be exact 'YYYY.MM.DD HH:MM:SS' calendar values.");
      return;
     }
   if(to_utc<=from_utc)
     {
      Print("InpUtcToExclusive must be later than InpUtcFrom.");
      return;
     }

   if(InpChunkHours<1 || InpChunkHours>24 || InpCopyRetries<1 ||
      InpCopyRetries>10 || InpMaxRangeDays<1 || InpMaxTicks<1)
     {
      Print("Invalid safety settings: chunk=1..24 hours, retries=1..10, "
            "max range days>=1 and max ticks>=1 are required.");
      return;
     }

   long range_seconds=(long)(to_utc-from_utc);
   if(range_seconds>(long)InpMaxRangeDays*24*60*60)
     {
      PrintFormat("Requested UTC range exceeds InpMaxRangeDays=%d. "
                  "Increase it explicitly if intentional.",InpMaxRangeDays);
      return;
     }

   string output_directory="";
   if(!NormalizeOutputDirectory(InpOutputDirectory,output_directory))
     {
      Print("InpOutputDirectory must be a safe relative sandbox path without '..'.");
      return;
     }

   string symbol=(StringLen(InpSymbol)>0 ? InpSymbol : _Symbol);
   long selected_value=0;
   ResetLastError();
   bool initially_selected=(SymbolInfoInteger(symbol,SYMBOL_SELECT,selected_value) &&
                            selected_value!=0);
   ResetLastError();
   if(!SymbolSelect(symbol,true))
     {
      PrintFormat("SymbolSelect failed for '%s'. Error %d",symbol,GetLastError());
      return;
     }

   long digits_value=0;
   ResetLastError();
   if(!SymbolInfoInteger(symbol,SYMBOL_DIGITS,digits_value) ||
      digits_value<0 || digits_value>16)
     {
      PrintFormat("Unable to obtain a usable SYMBOL_DIGITS for '%s'. Error %d",
                  symbol,GetLastError());
      RestoreMarketWatchSelection(symbol,initially_selected);
      return;
     }
   int digits=(int)digits_value;

   string prefix=SafeFileToken(InpFilePrefix);
   string symbol_token=SafeFileToken(symbol);
   string range_token=CompactTimeToken(InpUtcFrom)+"_"+
                      CompactTimeToken(InpUtcToExclusive);
   datetime export_created_utc=TimeGMT();
   if(export_created_utc<=0)
     {
      Print("TimeGMT() is unavailable; cannot create a bound export identifier.");
      RestoreMarketWatchSelection(symbol,initially_selected);
      return;
     }
   string export_id=StringFormat("mt5-%s-%s-%I64d-%I64u",
                                 StringSubstr(symbol_token,0,32),range_token,
                                 (long)export_created_utc,GetMicrosecondCount());
   if(StringLen(export_id)>128)
      export_id=StringSubstr(export_id,0,128);
   string base_name=prefix+"_"+symbol_token+"_"+range_token;
   string tick_final=output_directory+"\\"+base_name+"_ticks.csv";
   string spec_final=output_directory+"\\"+base_name+"_symbol_spec.csv";
   string tick_partial=tick_final+".partial";
   string spec_partial=spec_final+".partial";

   if(!InpOverwrite && (FinalOutputExists(tick_final) || FinalOutputExists(spec_final)))
     {
      Print("A final output already exists. Set InpOverwrite=true only after "
            "verifying the target range and files.");
      RestoreMarketWatchSelection(symbol,initially_selected);
      return;
     }

   int tick_handle=OpenCsvPartial(tick_partial);
   if(tick_handle==INVALID_HANDLE)
     {
      RestoreMarketWatchSelection(symbol,initially_selected);
      return;
     }

   ulong from_msc=(ulong)from_utc*1000;
   ulong to_exclusive_msc=(ulong)to_utc*1000;
   TickStats stats={};
   bool exported=ExportTicks(tick_handle,symbol,digits,from_msc,
                             to_exclusive_msc,export_id,stats);
   FileFlush(tick_handle);
   FileClose(tick_handle);

   if(!exported)
     {
      PrintFormat("EXPORT FAILED. Diagnostic partial file retained: %s",tick_partial);
      RestoreMarketWatchSelection(symbol,initially_selected);
      return;
     }

   if(!ExportSymbolSpec(spec_partial,symbol,InpUtcFrom,InpUtcToExclusive,
                        export_id,stats))
     {
      PrintFormat("EXPORT FAILED. Partial files retained: %s and %s",
                  tick_partial,spec_partial);
      RestoreMarketWatchSelection(symbol,initially_selected);
      return;
     }

   // Move the spec first. The tick final is the completion marker for the pair.
   if(!CommitPartial(spec_partial,spec_final))
     {
      RestoreMarketWatchSelection(symbol,initially_selected);
      return;
     }
   if(!CommitPartial(tick_partial,tick_final))
     {
      Print("The spec was committed but the tick final rename failed. "
            "Do not ingest the pair until the tick file is committed.");
      RestoreMarketWatchSelection(symbol,initially_selected);
      return;
     }

   string sandbox_root=(InpUseCommonFolder
                        ? TerminalInfoString(TERMINAL_COMMONDATA_PATH)+"\\Files"
                        : TerminalInfoString(TERMINAL_DATA_PATH)+"\\MQL5\\Files");
   PrintFormat("EXPORT COMPLETE: %I64d ticks",stats.total);
   PrintFormat("Ticks: %s\\%s",sandbox_root,tick_final);
   PrintFormat("Symbol spec: %s\\%s",sandbox_root,spec_final);
   if(stats.invalid_bid_ask>0 || stats.inverted_spread>0)
      PrintFormat("QUALITY WARNING: invalid Bid/Ask=%I64d inverted spread=%I64d. "
                  "Raw rows were preserved; downstream validation must reject or quarantine them.",
                  stats.invalid_bid_ask,stats.inverted_spread);
   RestoreMarketWatchSelection(symbol,initially_selected);
  }
