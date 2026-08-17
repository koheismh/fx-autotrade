//+------------------------------------------------------------------+
//|                                                CoreSignalProbe.mq5 |
//| Read-only closed-bar signal probe for the fx-autotrade project.   |
//+------------------------------------------------------------------+
#property copyright "fx-autotrade project"
#property version   "1.00"

// This EA deliberately contains no trading API calls.  It records the
// moving-average baseline signal on completed bars so that the Python
// strategy and the MQL5 execution environment can be compared before any
// order-management code is introduced.

input ENUM_TIMEFRAMES InpTimeframe       = PERIOD_H4;
input int             InpFastPeriod      = 3;
input int             InpSlowPeriod      = 8;
input bool            InpAllowShort     = true;
input string          InpOutputDirectory = "fx-autotrade\\signals";
input string          InpFilePrefix      = "core-signal";
input bool            InpUseCommonFolder = true;

const string SIGNAL_HEADER = "timestamp_server,signal,fast_sma,slow_sma\r\n";

int      g_handle = INVALID_HANDLE;
datetime g_last_bar = 0;

bool IsSafeRelativeDirectory(const string value)
  {
   if(StringLen(value)==0 || StringSubstr(value,0,1)=="\\")
      return(false);
   if(StringFind(value,"..")>=0 || StringFind(value,":")>=0 ||
      StringFind(value,"*")>=0 || StringFind(value,"?")>=0 ||
      StringFind(value,"\"")>=0 || StringFind(value,"<")>=0 ||
      StringFind(value,">")>=0 || StringFind(value,"|")>=0)
      return(false);
   return(true);
  }

string SafeToken(const string value)
  {
   string result="";
   for(int index=0;index<StringLen(value);index++)
     {
      int code=StringGetCharacter(value,index);
      bool allowed=(code>=48 && code<=57) ||
                   (code>=65 && code<=90) ||
                   (code>=97 && code<=122) ||
                   code==45 || code==95 || code==46;
      result+=(allowed ? StringSubstr(value,index,1) : "_");
     }
   return(StringLen(result)>0 ? result : "symbol");
  }

bool OpenOutput()
  {
   if(!IsSafeRelativeDirectory(InpOutputDirectory))
     {
      Print("InpOutputDirectory is not a safe relative directory");
      return(false);
     }

   string path=InpOutputDirectory+"\\"+InpFilePrefix+"_"+
               SafeToken(_Symbol)+".csv";
   int location=(InpUseCommonFolder ? FILE_COMMON : 0);
   if(FileIsExist(path,location))
     {
      PrintFormat("Output already exists; use a fresh InpFilePrefix: %s",path);
      return(false);
     }
   int flags=FILE_READ|FILE_WRITE|FILE_CSV|FILE_SHARE_READ|FILE_ANSI;
   if(InpUseCommonFolder)
      flags|=FILE_COMMON;

   ResetLastError();
   g_handle=FileOpen(path,flags,(short)0,CP_UTF8);
   if(g_handle==INVALID_HANDLE)
     {
      PrintFormat("FileOpen failed for '%s'. Error %d",path,GetLastError());
      return(false);
     }

   if(FileSize(g_handle)==0)
     {
      if(FileWriteString(g_handle,SIGNAL_HEADER)==0)
        {
         PrintFormat("Unable to write signal header. Error %d",GetLastError());
         FileClose(g_handle);
         g_handle=INVALID_HANDLE;
         return(false);
        }
      FileFlush(g_handle);
     }
   FileSeek(g_handle,0,SEEK_END);
   return(true);
  }

bool CalculateSignal(const int shift,int &signal,double &fast,double &slow)
  {
   fast=0.0;
   slow=0.0;
   for(int index=0;index<InpSlowPeriod;index++)
     {
      ResetLastError();
      double close_price=iClose(_Symbol,InpTimeframe,shift+index);
      if(close_price<=0.0 || GetLastError()!=0)
         return(false);
      slow+=close_price;
      if(index<InpFastPeriod)
         fast+=close_price;
     }
   fast/=InpFastPeriod;
   slow/=InpSlowPeriod;
   signal=0;
   if(fast>slow)
      signal=1;
   else if(fast<slow && InpAllowShort)
      signal=-1;
   return(true);
  }

void RecordCompletedBar()
  {
   if(g_handle==INVALID_HANDLE)
      return;

   int signal=0;
   double fast=0.0;
   double slow=0.0;
   if(!CalculateSignal(1,signal,fast,slow))
     {
      Print("Insufficient closed-bar history for signal calculation");
      return;
     }

   datetime bar_time=iTime(_Symbol,InpTimeframe,1);
   if(bar_time<=0)
      return;

   string row=TimeToString(bar_time,TIME_DATE|TIME_MINUTES|TIME_SECONDS)+","+
              IntegerToString(signal)+","+DoubleToString(fast,8)+","+
              DoubleToString(slow,8)+"\r\n";
   if(FileWriteString(g_handle,row)==0)
     {
      PrintFormat("Unable to write signal row. Error %d",GetLastError());
      return;
     }
   FileFlush(g_handle);
  }

int OnInit()
  {
   if(InpFastPeriod<=0 || InpSlowPeriod<=InpFastPeriod)
     {
      Print("Invalid moving-average periods");
      return(INIT_PARAMETERS_INCORRECT);
     }
   if(!OpenOutput())
      return(INIT_FAILED);
   return(INIT_SUCCEEDED);
  }

void OnTick()
  {
   datetime current_bar=iTime(_Symbol,InpTimeframe,0);
   if(current_bar<=0 || current_bar==g_last_bar)
      return;
   g_last_bar=current_bar;
   RecordCompletedBar();
  }

void OnDeinit(const int reason)
  {
   if(g_handle!=INVALID_HANDLE)
     {
      FileFlush(g_handle);
      FileClose(g_handle);
      g_handle=INVALID_HANDLE;
     }
  }
