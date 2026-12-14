import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;

void main() => runApp(const SignalDoctorApp());

const ink = Color(0xFF08111F);
const panel = Color(0xFF111D2C);
const panel2 = Color(0xFF172638);
const teal = Color(0xFF31D0B0);
const muted = Color(0xFF91A1B5);
const line = Color(0xFF26384B);

class SignalDoctorApp extends StatelessWidget {
  const SignalDoctorApp({super.key});
  @override
  Widget build(BuildContext context) => MaterialApp(
    title: 'Signal Doctor Pro', debugShowCheckedModeBanner: false,
    theme: ThemeData(
      useMaterial3: true, brightness: Brightness.dark,
      scaffoldBackgroundColor: ink,
      colorScheme: const ColorScheme.dark(primary: teal, secondary: Color(0xFF79A9FF), surface: panel),
      cardTheme: const CardThemeData(color: panel, elevation: 0, margin: EdgeInsets.zero),
      inputDecorationTheme: InputDecorationTheme(
        filled: true, fillColor: const Color(0xFF0D1826),
        labelStyle: const TextStyle(color: muted), hintStyle: const TextStyle(color: muted),
        border: OutlineInputBorder(borderRadius: BorderRadius.circular(13), borderSide: const BorderSide(color: line)),
        enabledBorder: OutlineInputBorder(borderRadius: BorderRadius.circular(13), borderSide: const BorderSide(color: line)),
        focusedBorder: OutlineInputBorder(borderRadius: BorderRadius.circular(13), borderSide: const BorderSide(color: teal, width: 1.4)),
        contentPadding: const EdgeInsets.symmetric(horizontal: 14, vertical: 14),
      ),
    ), home: const AppShell(),
  );
}

class ApiService {
  ApiService(this.baseUrl);
  final String baseUrl;
  Uri _uri(String path) => Uri.parse('${baseUrl.replaceFirst(RegExp(r'/+$'), '')}$path');
  Future<Map<String,dynamic>> _get(String path) async {
    final r = await http.get(_uri(path)).timeout(const Duration(seconds: 10));
    if (r.statusCode != 200) throw Exception('HTTP ${r.statusCode}: ${r.body}');
    return jsonDecode(r.body) as Map<String,dynamic>;
  }
  Future<Map<String,dynamic>> health() => _get('/health');
  Future<Map<String,dynamic>> mlStatus() => _get('/ml/status');
  Future<List<dynamic>> signals() async {
    final r = await http.get(_uri('/signals')).timeout(const Duration(seconds: 10));
    if (r.statusCode != 200) throw Exception('HTTP ${r.statusCode}');
    return jsonDecode(r.body) as List<dynamic>;
  }
  Future<List<dynamic>> journal() async {
    final r = await http.get(_uri('/journal/trades')).timeout(const Duration(seconds: 10));
    if (r.statusCode != 200) throw Exception('HTTP ${r.statusCode}');
    return jsonDecode(r.body) as List<dynamic>;
  }
  Future<Map<String,dynamic>> createSignal({required String symbol, required String direction, required double entry, required double stopLoss, required double target1}) async {
    final r = await http.post(_uri('/signals'), headers: {'Content-Type':'application/json'}, body: jsonEncode({
      'symbol': symbol, 'direction': direction, 'entry': entry, 'stop_loss': stopLoss, 'target1': target1,
    })).timeout(const Duration(seconds: 15));
    if (r.statusCode != 200) throw Exception('Save signal HTTP ${r.statusCode}: ${r.body}');
    return jsonDecode(r.body) as Map<String,dynamic>;
  }
  Future<Map<String,dynamic>> analyze(String symbol, String direction, Map<String,dynamic> features) async {
    final r = await http.post(_uri('/signals/analyze'), headers: {'Content-Type':'application/json'},
      body: jsonEncode({'symbol':symbol,'direction':direction,'features':features})).timeout(const Duration(seconds: 20));
    if (r.statusCode != 200) throw Exception('Analysis HTTP ${r.statusCode}: ${r.body}');
    return jsonDecode(r.body) as Map<String,dynamic>;
  }
}

class AppShell extends StatefulWidget { const AppShell({super.key}); @override State<AppShell> createState()=>_AppShellState(); }
class _AppShellState extends State<AppShell> {
  int index=0;
  String apiUrl = const String.fromEnvironment('SDP_API_URL', defaultValue: 'http://127.0.0.1:8000/api/v1');
  String connection='Checking'; String apiVersion='—'; String? connectionError;
  Map<String,dynamic> ml={'status':'UNKNOWN','probabilities_enabled':false};
  List<dynamic> signals=[]; List<dynamic> trades=[]; bool refreshing=false;
  ApiService get api=>ApiService(apiUrl);
  @override void initState(){super.initState(); refreshAll();}
  Future<void> refreshAll() async {
    setState(()=>refreshing=true);
    try {
      final h=await api.health();
      final m=await api.mlStatus();
      final s=await api.signals();
      final j=await api.journal();
      if(!mounted)return;
      setState(() { connection='Connected'; connectionError=null; apiVersion='${h['version']??'—'}'; ml=m; signals=s; trades=j; });
    } catch(e) { if(mounted)setState(() { connection='Offline'; connectionError=e.toString(); }); }
    finally { if(mounted)setState(()=>refreshing=false); }
  }
  @override Widget build(BuildContext context) {
    final pages=<Widget>[
      DashboardPage(connection:connection,apiVersion:apiVersion,signals:signals,trades:trades,ml:ml,refreshing:refreshing,onRefresh:refreshAll,onOpenSignals:()=>setState(()=>index=1)),
      SignalPage(api:api,onSaved:refreshAll),
      IntelligencePage(ml:ml,onRefresh:refreshAll),
      JournalPage(trades:trades,onRefresh:refreshAll),
      SettingsPage(url:apiUrl,status:connection,error:connectionError,onSave:(v)async{setState(()=>apiUrl=v);await refreshAll();}),
    ];
    return Scaffold(body:SafeArea(child:IndexedStack(index:index,children:pages)),bottomNavigationBar:NavigationBar(
      backgroundColor: const Color(0xFF0E1926), indicatorColor: teal.withOpacity(.16), selectedIndex:index,
      onDestinationSelected:(v)=>setState(()=>index=v), labelBehavior:NavigationDestinationLabelBehavior.alwaysShow,
      destinations:const [
        NavigationDestination(icon:Icon(Icons.space_dashboard_outlined),selectedIcon:Icon(Icons.space_dashboard),label:'Overview'),
        NavigationDestination(icon:Icon(Icons.show_chart),selectedIcon:Icon(Icons.candlestick_chart),label:'Analyze'),
        NavigationDestination(icon:Icon(Icons.insights_outlined),selectedIcon:Icon(Icons.insights),label:'Intelligence'),
        NavigationDestination(icon:Icon(Icons.menu_book_outlined),selectedIcon:Icon(Icons.menu_book),label:'Journal'),
        NavigationDestination(icon:Icon(Icons.tune),selectedIcon:Icon(Icons.tune),label:'Settings'),
      ]));
  }
}

class PageFrame extends StatelessWidget {
  const PageFrame({super.key,required this.kicker,required this.title,required this.subtitle,required this.children, this.trailing});
  final String kicker,title,subtitle; final List<Widget> children; final Widget? trailing;
  @override Widget build(BuildContext context)=>CustomScrollView(slivers:[
    SliverPadding(padding:const EdgeInsets.fromLTRB(20,18,20,8),sliver:SliverToBoxAdapter(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[
      Row(children:[Expanded(child:Text(kicker.toUpperCase(),style:const TextStyle(color:teal,fontSize:11,fontWeight:FontWeight.w800,letterSpacing:2))),if(trailing!=null)trailing!]),
      const SizedBox(height:7),Text(title,style:const TextStyle(fontSize:27,fontWeight:FontWeight.w800,letterSpacing:-.7)),
      const SizedBox(height:4),Text(subtitle,style:const TextStyle(color:muted,fontSize:13)),
    ]))),
    SliverPadding(padding:const EdgeInsets.fromLTRB(16,10,16,24),sliver:SliverList(delegate:SliverChildListDelegate(children))),
  ]);
}

class Panel extends StatelessWidget {
  const Panel({super.key,required this.child,this.padding=16}); final Widget child; final double padding;
  @override Widget build(BuildContext context)=>Container(margin:const EdgeInsets.only(bottom:13),padding:EdgeInsets.all(padding),decoration:BoxDecoration(color:panel,borderRadius:BorderRadius.circular(19),border:Border.all(color:line.withOpacity(.65))),child:child);
}

class SectionTitle extends StatelessWidget { const SectionTitle(this.title,{super.key,this.action}); final String title; final Widget? action; @override Widget build(BuildContext context)=>Row(children:[Expanded(child:Text(title,style:const TextStyle(fontSize:15,fontWeight:FontWeight.w700))),if(action!=null)action!]); }

class DashboardPage extends StatelessWidget {
  const DashboardPage({super.key,required this.connection,required this.apiVersion,required this.signals,required this.trades,required this.ml,required this.refreshing,required this.onRefresh,required this.onOpenSignals});
  final String connection,apiVersion; final List<dynamic> signals,trades; final Map<String,dynamic> ml; final bool refreshing; final VoidCallback onRefresh,onOpenSignals;
  @override Widget build(BuildContext context)=>PageFrame(kicker:'Signal Doctor Pro  /  V6.0.0',title:'Trading overview',subtitle:'Your market intelligence workspace',trailing:refreshing?const SizedBox(width:20,height:20,child:CircularProgressIndicator(strokeWidth:2)):IconButton(onPressed:onRefresh,icon:const Icon(Icons.refresh,color:teal)),children:[
    Panel(child:Row(children:[Container(width:42,height:42,decoration:BoxDecoration(color:(connection=='Connected'?teal:Colors.orange).withOpacity(.13),borderRadius:BorderRadius.circular(13)),child:Icon(connection=='Connected'?Icons.cloud_done:Icons.cloud_off,color:connection=='Connected'?teal:Colors.orange)),const SizedBox(width:12),Expanded(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text('Backend $connection',style:const TextStyle(fontWeight:FontWeight.w700)),Text('API v$apiVersion  •  ${connection=='Connected'?'Services responding':'Check connection settings'}',style:const TextStyle(color:muted,fontSize:12))])),Container(width:8,height:8,decoration:BoxDecoration(color:connection=='Connected'?teal:Colors.orange,shape:BoxShape.circle))])),
    Row(children:[Expanded(child:StatTile(label:'Saved signals',value:'${signals.length}',icon:Icons.bolt,color:teal)),const SizedBox(width:10),Expanded(child:StatTile(label:'Journal trades',value:'${trades.length}',icon:Icons.receipt_long,color:const Color(0xFF79A9FF)))]),
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Quick actions'),const SizedBox(height:14),Row(children:[Expanded(child:ActionTile(icon:Icons.add_chart,label:'Analyze signal',onTap:onOpenSignals)),const SizedBox(width:10),Expanded(child:ActionTile(icon:Icons.insights,label:'Model status',onTap:()=>Navigator.of(context).push(MaterialPageRoute(builder:(_)=>Scaffold(backgroundColor:ink,body:SafeArea(child:IntelligencePage(ml:ml,onRefresh:onRefresh)))))))])])),
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Intelligence status'),const SizedBox(height:12),StatusLine(label:'Signal validation',value:'Available',good:true),StatusLine(label:'ML probability',value:ml['probabilities_enabled']==true?'Validated model active':'Not enabled',good:ml['probabilities_enabled']==true),StatusLine(label:'Upstox market feed',value:'Configure credentials',good:false),StatusLine(label:'Backtesting',value:'Engine setup required',good:false)])),
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Recent signals',action:const Text('${signals.length} total',style:const TextStyle(color:muted,fontSize:12))),const SizedBox(height:10),if(signals.isEmpty)const EmptyState(icon:Icons.inbox_outlined,title:'No saved signals yet',subtitle:'Analyze a setup and save it to start your signal history.') else ...signals.take(4).map((s)=>SignalListRow(item:Map<String,dynamic>.from(s as Map)))])),
    const Text('Risk note: Signal quality scores are not win probabilities. Use position sizing and independent risk controls.',style:TextStyle(color:muted,fontSize:11,height:1.5)),
  ]);
}

class SignalPage extends StatefulWidget { const SignalPage({super.key,required this.api,required this.onSaved}); final ApiService api; final VoidCallback onSaved; @override State<SignalPage> createState()=>_SignalPageState(); }
class _SignalPageState extends State<SignalPage> {
  final symbol=TextEditingController(); final entry=TextEditingController(); final stop=TextEditingController(); final target=TextEditingController();
  String direction='LONG'; bool busy=false; bool saving=false; String? error; String? saveMessage; Map<String,dynamic>? result;
  @override void dispose(){symbol.dispose();entry.dispose();stop.dispose();target.dispose();super.dispose();}
  Future<void> analyze() async {
    FocusScope.of(context).unfocus();
    final e=double.tryParse(entry.text),s=double.tryParse(stop.text),t=double.tryParse(target.text);
    if(symbol.text.trim().isEmpty||e==null||s==null||t==null||e<=0||s<=0||t<=0){setState(()=>error='Enter a symbol and valid positive Entry, Stop Loss and Target 1 values.');return;}
    if((direction=='LONG'&&(s>=e||t<=e))||(direction=='SHORT'&&(s<=e||t>=e))){setState(()=>error='Check price levels: LONG requires SL < Entry < Target; SHORT requires Target < Entry < SL.');return;}
    setState(() { busy=true; error=null; result=null; });
    try { final risk=(e-s).abs(); final reward=(t-e).abs(); final r=await widget.api.analyze(symbol.text.trim().toUpperCase(),direction,{'price':e,'entry':e,'sl':s,'t1':t,'rr_t1':reward/risk}); if(mounted)setState(()=>result=r); }
    catch(ex){if(mounted)setState(()=>error=ex.toString());}
    finally{if(mounted)setState(()=>busy=false);}
  }
  Future<void> saveSignal() async {
    final e=double.tryParse(entry.text), s=double.tryParse(stop.text), t=double.tryParse(target.text);
    if(e==null||s==null||t==null){setState(()=>saveMessage='Enter valid price levels before saving.');return;}
    setState(() { saving=true; saveMessage=null; });
    try { final saved=await widget.api.createSignal(symbol:symbol.text.trim().toUpperCase(),direction:direction,entry:e,stopLoss:s,target1:t); if(mounted){setState(()=>saveMessage='Saved successfully · ID ${saved['id']}');widget.onSaved();} }
    catch(ex){if(mounted)setState(()=>saveMessage='Save failed: $ex');}
    finally{if(mounted)setState(()=>saving=false);}
  }
  @override Widget build(BuildContext context)=>PageFrame(kicker:'Signal workspace',title:'Analyze a setup',subtitle:'Validate structure, risk and evidence before execution',children:[
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Signal details'),const SizedBox(height:14),TextField(controller:symbol,textCapitalization:TextCapitalization.characters,decoration:const InputDecoration(labelText:'Trading symbol',hintText:'e.g. RELIANCE, NIFTY')),const SizedBox(height:12),DropdownButtonFormField<String>(value:direction,decoration:const InputDecoration(labelText:'Trade direction'),items:const [DropdownMenuItem(value:'LONG',child:Text('LONG  ·  Buy setup')),DropdownMenuItem(value:'SHORT',child:Text('SHORT  ·  Sell setup'))],onChanged:(v)=>setState(()=>direction=v??'LONG')),
      const SizedBox(height:12),Row(children:[Expanded(child:PriceField(label:'Entry price',controller:entry)),const SizedBox(width:9),Expanded(child:PriceField(label:'Stop loss',controller:stop))]),const SizedBox(height:12),PriceField(label:'Target 1',controller:target),const SizedBox(height:17),SizedBox(width:double.infinity,height:50,child:FilledButton.icon(onPressed:busy?null:analyze,icon:busy?const SizedBox(width:17,height:17,child:CircularProgressIndicator(strokeWidth:2)):const Icon(Icons.auto_graph),label:Text(busy?'ANALYZING SETUP':'RUN ANALYSIS'))),if(error!=null)Padding(padding:const EdgeInsets.only(top:12),child:Text(error!,style:const TextStyle(color:Color(0xFFFF7777),fontSize:12))),
    ])),
    if(result!=null)Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[AnalysisReport(result:result!),const SizedBox(height:12),SizedBox(width:double.infinity,child:OutlinedButton.icon(onPressed:saving?null:saveSignal,icon:const Icon(Icons.bookmark_add_outlined),label:Text(saving?'SAVING...':'SAVE SIGNAL'))),if(saveMessage!=null)Padding(padding:const EdgeInsets.only(top:8),child:Text(saveMessage!,style:const TextStyle(color:teal,fontSize:11)))])),
    const Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('Analysis coverage'),SizedBox(height:8),Text('The current V5.4.18-derived engine evaluates supplied evidence. For full trend, momentum, volume and VWAP scoring, connect a validated candle/indicator feed. Missing inputs remain missing; they are not guessed.',style:TextStyle(color:muted,height:1.55,fontSize:12))])),
  ]);
}

class AnalysisReport extends StatelessWidget { const AnalysisReport({super.key,required this.result}); final Map<String,dynamic> result; @override Widget build(BuildContext context){final reasons=(result['reasons'] as List?)??[];final score=result['score']??'—';return Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Decision report'),const SizedBox(height:13),Row(children:[Expanded(child:BigMetric(label:'Quality score',value:'$score',suffix:'/100')),const SizedBox(width:10),Expanded(child:BigMetric(label:'Grade',value:'${result['grade']??'—'}')),const SizedBox(width:10),Expanded(child:BigMetric(label:'Decision',value:'${result['action']??'—'}'))]),const Divider(color:line,height:25),Text('Data completeness  ${result['data_quality']??'—'}%',style:const TextStyle(fontWeight:FontWeight.w700)),const SizedBox(height:10),const Text('Key findings',style:TextStyle(color:muted,fontSize:12,fontWeight:FontWeight.w600)),const SizedBox(height:7),if(reasons.isEmpty)const Text('No additional reasons returned.') else ...reasons.map((r)=>Padding(padding:const EdgeInsets.only(bottom:6),child:Row(crossAxisAlignment:CrossAxisAlignment.start,children:[const Icon(Icons.circle,size:6,color:teal),const SizedBox(width:8),Expanded(child:Text('$r',style:const TextStyle(fontSize:12,height:1.4)))]))),const SizedBox(height:8),const Text('This is a heuristic setup-quality assessment, not a win probability or a guaranteed trade outcome.',style:TextStyle(color:Color(0xFFFFC46B),fontSize:11,height:1.4))]);} }

class IntelligencePage extends StatelessWidget { const IntelligencePage({super.key,required this.ml,required this.onRefresh}); final Map<String,dynamic> ml; final VoidCallback onRefresh; @override Widget build(BuildContext context){final enabled=ml['probabilities_enabled']==true;return PageFrame(kicker:'Evidence & model governance',title:'Intelligence center',subtitle:'Model readiness, prediction controls and validation',trailing:IconButton(onPressed:onRefresh,icon:const Icon(Icons.refresh,color:teal)),children:[Panel(child:Row(children:[Icon(enabled?Icons.verified:Icons.model_training,color:enabled?teal:Colors.orange,size:30),const SizedBox(width:12),Expanded(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text(enabled?'Validated model active':'Model not deployed',style:const TextStyle(fontWeight:FontWeight.w700,fontSize:16)),Text('Status: ${ml['status']??'UNKNOWN'}',style:const TextStyle(color:muted,fontSize:12))]))])),Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Prediction availability'),const SizedBox(height:12),_AvailabilityRow(label:'T1 win probability',value:enabled?'Enabled':'Unavailable',active:enabled),_AvailabilityRow(label:'T2 probability',value:enabled?'Check model output':'Unavailable',active:enabled),_AvailabilityRow(label:'Stop-loss risk',value:enabled?'Check model output':'Unavailable',active:enabled),_AvailabilityRow(label:'Calibration',value:ml['calibration_status']??'Not verified',active:ml['calibration_status']=='PASSED')])),const Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('Required before release'),SizedBox(height:10),Bullet('Chronological train / validation / test split'),Bullet('No future-candle or target leakage'),Bullet('Probability calibration and reliability checks'),Bullet('Out-of-sample performance and drift monitoring'),Bullet('Model version, dataset hash and audit record')])),const Text('A heuristic score must never be displayed as a T1 probability. The prediction endpoint remains disabled until a validated model is registered.',style:TextStyle(color:muted,fontSize:11,height:1.5))]);} }

class JournalPage extends StatelessWidget {
  const JournalPage({
    super.key,
    required this.trades,
    required this.onRefresh,
  });

  final List<dynamic> trades;
  final VoidCallback onRefresh;

  @override
  Widget build(BuildContext context) {
    final openCount = trades.where((trade) {
      return (trade as Map)['outcome'] == 'OPEN';
    }).length;

    return PageFrame(
      kicker: 'Execution records',
      title: 'Trade journal',
      subtitle: 'Review recorded outcomes and execution history',
      trailing: IconButton(
        onPressed: onRefresh,
        icon: const Icon(Icons.refresh, color: teal),
      ),
      children: [
        Panel(
          child: Row(
            children: [
              Expanded(
                child: BigMetric(
                  label: 'Recorded trades',
                  value: '${trades.length}',
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: BigMetric(
                  label: 'Open positions',
                  value: '$openCount',
                ),
              ),
            ],
          ),
        ),
        if (trades.isEmpty)
          const Panel(
            child: EmptyState(
              icon: Icons.menu_book_outlined,
              title: 'Your journal is empty',
              subtitle: 'Trade records will appear here when they are added through the journal API.',
            ),
          )
        else
          ...trades.map((trade) {
            return Panel(
              child: JournalRow(
                item: Map<String, dynamic>.from(trade as Map),
              ),
            );
          }),
      ],
    );
  }
}

class SettingsPage extends StatefulWidget { const SettingsPage({super.key,required this.url,required this.status,required this.error,required this.onSave}); final String url,status; final String? error; final Future<void> Function(String) onSave; @override State<SettingsPage> createState()=>_SettingsPageState(); }
class _SettingsPageState extends State<SettingsPage>{late final TextEditingController url; bool saving=false; @override void initState(){super.initState();url=TextEditingController(text:widget.url);}@override void dispose(){url.dispose();super.dispose();} @override Widget build(BuildContext context)=>PageFrame(kicker:'Application configuration',title:'Settings',subtitle:'Backend endpoint and service connectivity',children:[Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Backend connection'),const SizedBox(height:12),TextField(controller:url,keyboardType:TextInputType.url,decoration:const InputDecoration(labelText:'API base URL',hintText:'http://127.0.0.1:8000/api/v1')),const SizedBox(height:10),Text('Current status: ${widget.status}',style:TextStyle(color:widget.status=='Connected'?teal:Colors.orange,fontWeight:FontWeight.w700)),if(widget.error!=null)Padding(padding:const EdgeInsets.only(top:8),child:Text(widget.error!,style:const TextStyle(color:Color(0xFFFF7777),fontSize:11))),const SizedBox(height:13),SizedBox(width:double.infinity,child:FilledButton(onPressed:saving?null:()async{setState(()=>saving=true);await widget.onSave(url.text.trim());if(mounted)setState(()=>saving=false);},child:Text(saving?'CHECKING...':'SAVE & TEST CONNECTION')))])),const Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('Service configuration'),SizedBox(height:10),StatusLine(label:'Upstox market data',value:'Not configured',good:false),StatusLine(label:'Firebase authentication',value:'Not configured',good:false),StatusLine(label:'Cloud sync',value:'Not configured',good:false),StatusLine(label:'Play Billing / premium',value:'Not configured',good:false)])),const Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('Build information'),SizedBox(height:8),Text('Signal Doctor Pro 6.0.0 • Flutter Android client • API v1',style:TextStyle(color:muted,fontSize:12)),SizedBox(height:7),Text('Never place Upstox access tokens, Firebase service credentials or private keys in screenshots or a public Git repository.',style:TextStyle(color:Color(0xFFFFC46B),fontSize:11,height:1.5))]))]);}

class StatTile extends StatelessWidget{const StatTile({super.key,required this.label,required this.value,required this.icon,required this.color});final String label,value;final IconData icon;final Color color;@override Widget build(BuildContext context)=>Container(padding:const EdgeInsets.all(15),decoration:BoxDecoration(color:panel,borderRadius:BorderRadius.circular(18),border:Border.all(color:line.withOpacity(.6))),child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Icon(icon,color:color,size:20),const SizedBox(height:13),Text(value,style:const TextStyle(fontSize:25,fontWeight:FontWeight.w800)),Text(label,style:const TextStyle(color:muted,fontSize:11))]));}
class ActionTile extends StatelessWidget{const ActionTile({super.key,required this.icon,required this.label,required this.onTap});final IconData icon;final String label;final VoidCallback onTap;@override Widget build(BuildContext context)=>InkWell(onTap:onTap,borderRadius:BorderRadius.circular(14),child:Container(padding:const EdgeInsets.all(13),decoration:BoxDecoration(color:panel2,borderRadius:BorderRadius.circular(14)),child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Icon(icon,color:teal),const SizedBox(height:9),Text(label,style:const TextStyle(fontWeight:FontWeight.w600,fontSize:12))])));}
class StatusLine extends StatelessWidget{const StatusLine({super.key,required this.label,required this.value,required this.good});final String label,value;final bool good;@override Widget build(BuildContext context)=>Padding(padding:const EdgeInsets.symmetric(vertical:6),child:Row(children:[Icon(good?Icons.check_circle:Icons.pending_outlined,color:good?teal:Colors.orange,size:16),const SizedBox(width:9),Expanded(child:Text(label,style:const TextStyle(fontSize:12))),Text(value,style:const TextStyle(color:muted,fontSize:11))]));}
class _AvailabilityRow extends StatelessWidget{const _AvailabilityRow({required this.label,required this.value,required this.active});final String label,value;final bool active;@override Widget build(BuildContext context)=>StatusLine(label:label,value:value,good:active);}
class Bullet extends StatelessWidget{const Bullet(this.text,{super.key});final String text;@override Widget build(BuildContext context)=>Padding(padding:const EdgeInsets.symmetric(vertical:5),child:Row(crossAxisAlignment:CrossAxisAlignment.start,children:[const Icon(Icons.check,color:teal,size:16),const SizedBox(width:9),Expanded(child:Text(text,style:const TextStyle(fontSize:12,color:muted)))]));}
class PriceField extends StatelessWidget{const PriceField({super.key,required this.label,required this.controller});final String label;final TextEditingController controller;@override Widget build(BuildContext context)=>TextField(controller:controller,keyboardType:const TextInputType.numberWithOptions(decimal:true),decoration:InputDecoration(labelText:label));}
class BigMetric extends StatelessWidget{const BigMetric({super.key,required this.label,required this.value,this.suffix=''});final String label,value,suffix;@override Widget build(BuildContext context)=>Container(padding:const EdgeInsets.all(12),decoration:BoxDecoration(color:panel2,borderRadius:BorderRadius.circular(13)),child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text(label,style:const TextStyle(color:muted,fontSize:10)),const SizedBox(height:5),Text('$value$suffix',maxLines:1,overflow:TextOverflow.ellipsis,style:const TextStyle(fontSize:19,fontWeight:FontWeight.w800))]));}
class EmptyState extends StatelessWidget{const EmptyState({super.key,required this.icon,required this.title,required this.subtitle});final IconData icon;final String title,subtitle;@override Widget build(BuildContext context)=>Center(child:Padding(padding:const EdgeInsets.symmetric(vertical:20),child:Column(children:[Icon(icon,color:muted,size:30),const SizedBox(height:8),Text(title,style:const TextStyle(fontWeight:FontWeight.w700)),const SizedBox(height:4),Text(subtitle,textAlign:TextAlign.center,style:const TextStyle(color:muted,fontSize:11,height:1.4))])));}
class SignalListRow extends StatelessWidget{const SignalListRow({super.key,required this.item});final Map<String,dynamic> item;@override Widget build(BuildContext context)=>Padding(padding:const EdgeInsets.symmetric(vertical:7),child:Row(children:[Container(width:34,height:34,decoration:BoxDecoration(color:teal.withOpacity(.12),borderRadius:BorderRadius.circular(10)),child:Icon(item['direction']=='SHORT'?Icons.south_west:Icons.north_east,color:teal,size:18)),const SizedBox(width:10),Expanded(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text('${item['symbol']??'—'}  ·  ${item['direction']??'—'}',style:const TextStyle(fontWeight:FontWeight.w700,fontSize:12)),Text('Entry ${item['entry']??'—'}  /  SL ${item['stop_loss']??'—'}',style:const TextStyle(color:muted,fontSize:10))])),Text('${item['status']??'NEW'}',style:const TextStyle(color:teal,fontSize:10,fontWeight:FontWeight.w700))]));}
class JournalRow extends StatelessWidget {
  const JournalRow({
    super.key,
    required this.item,
  });

  final Map<String, dynamic> item;

  @override
  Widget build(BuildContext context) {
    final outcome = item['outcome'] ?? 'OPEN';
    final entry = item['entry_price'] ?? '—';
    final exit = item['exit_price'] ?? '—';
    final realizedR = item['realized_r'] ?? '—';

    return Row(
      children: [
        const Icon(Icons.receipt_long, color: teal),
        const SizedBox(width: 10),
        Expanded(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                '$outcome',
                style: const TextStyle(fontWeight: FontWeight.w700),
              ),
              Text(
                'Entry $entry  •  Exit $exit',
                style: const TextStyle(color: muted, fontSize: 11),
              ),
            ],
          ),
        ),
        Text(
          '$realizedR R',
          style: const TextStyle(fontWeight: FontWeight.w700),
        ),
      ],
    );
  }
}
