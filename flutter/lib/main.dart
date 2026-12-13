import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;
import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_auth/firebase_auth.dart';
import 'package:firebase_app_check/firebase_app_check.dart';
import 'package:file_picker/file_picker.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  const apiKey = String.fromEnvironment('FIREBASE_API_KEY');
  const appId = String.fromEnvironment('FIREBASE_APP_ID');
  const projectId = String.fromEnvironment('FIREBASE_PROJECT_ID');
  const senderId = String.fromEnvironment('FIREBASE_MESSAGING_SENDER_ID');
  var firebaseReady = false;
  if ([apiKey, appId, projectId, senderId].every((v) => v.isNotEmpty)) {
    await Firebase.initializeApp(options: FirebaseOptions(apiKey: apiKey, appId: appId, projectId: projectId, messagingSenderId: senderId));
    await FirebaseAppCheck.instance.activate(androidProvider: AndroidProvider.playIntegrity);
    firebaseReady = true;
  }
  runApp(SignalDoctorApp(firebaseReady: firebaseReady));
}

const ink = Color(0xFF08111F);
const panel = Color(0xFF111D2C);
const panel2 = Color(0xFF172638);
const teal = Color(0xFF31D0B0);
const muted = Color(0xFF91A1B5);
const line = Color(0xFF26384B);

class SignalDoctorApp extends StatelessWidget {
  const SignalDoctorApp({super.key, required this.firebaseReady});
  final bool firebaseReady;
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
    ), home: firebaseReady ? const AuthGate() : const FirebaseSetupPage(),
  );
}

class ApiService {
  ApiService(this.baseUrl);
  final String baseUrl;
  Uri _uri(String path) => Uri.parse('${baseUrl.replaceFirst(RegExp(r'/+$'), '')}$path');
  Future<Map<String,String>> _headers({bool json=false}) async { final token = await FirebaseAuth.instance.currentUser?.getIdToken(); final check = await FirebaseAppCheck.instance.getToken(); return {if(json)'Content-Type':'application/json', if(token!=null)'Authorization':'Bearer $token', if(check!=null)'X-Firebase-AppCheck':check}; }
  Future<Map<String,dynamic>> _get(String path) async {
    final r = await http.get(_uri(path), headers: await _headers()).timeout(const Duration(seconds: 10));
    if (r.statusCode != 200) throw Exception('HTTP ${r.statusCode}: ${r.body}');
    return jsonDecode(r.body) as Map<String,dynamic>;
  }
  Future<Map<String,dynamic>> health() => _get('/health');
  Future<Map<String,dynamic>> paperWallet() => _get('/paper/wallet');
  Future<List<dynamic>> paperPositions() async { final r=await http.get(_uri('/paper/positions'),headers:await _headers()).timeout(const Duration(seconds:15)); if(r.statusCode!=200)throw Exception('Paper positions HTTP ${r.statusCode}: ${r.body}'); return jsonDecode(r.body) as List<dynamic>; }
  Future<Map<String,dynamic>> paperOrder({required String symbol,required String direction,required int quantity,required double price}) async { final r=await http.post(_uri('/paper/orders'),headers:await _headers(json:true),body:jsonEncode({'symbol':symbol,'direction':direction,'quantity':quantity,'reference_price':price,'price_source':'MANUAL_REFERENCE','client_order_id':'${DateTime.now().microsecondsSinceEpoch}'})).timeout(const Duration(seconds:20)); if(r.statusCode!=200)throw Exception('Paper order HTTP ${r.statusCode}: ${r.body}'); return jsonDecode(r.body) as Map<String,dynamic>; }
  Future<Map<String,dynamic>> paperMark(String symbol,double price) async { final r=await http.post(_uri('/paper/mark'),headers:await _headers(json:true),body:jsonEncode({'symbol':symbol,'price':price,'price_source':'MANUAL_REFERENCE'})).timeout(const Duration(seconds:15)); if(r.statusCode!=200)throw Exception('Paper mark HTTP ${r.statusCode}: ${r.body}'); return jsonDecode(r.body) as Map<String,dynamic>; }
  Future<Map<String,dynamic>> paperClose(String id,double price) async { final r=await http.post(_uri('/paper/positions/$id/close'),headers:await _headers(json:true),body:jsonEncode({'reference_price':price,'price_source':'MANUAL_REFERENCE'})).timeout(const Duration(seconds:20)); if(r.statusCode!=200)throw Exception('Paper close HTTP ${r.statusCode}: ${r.body}'); return jsonDecode(r.body) as Map<String,dynamic>; }
  Future<Map<String,dynamic>> askChatGPT(String question,{Map<String,dynamic> context=const {}}) async { final r=await http.post(_uri('/ai/assistant'),headers:await _headers(json:true),body:jsonEncode({'question':question,'context':context})).timeout(const Duration(seconds:45)); if(r.statusCode!=200)throw Exception('ChatGPT HTTP ${r.statusCode}: ${r.body}'); return jsonDecode(r.body) as Map<String,dynamic>; }

  Future<Map<String,dynamic>> mlStatus() => _get('/ml/status');
  Future<List<dynamic>> signals() async {
    final r = await http.get(_uri('/signals'), headers: await _headers()).timeout(const Duration(seconds: 10));
    if (r.statusCode != 200) throw Exception('HTTP ${r.statusCode}');
    return jsonDecode(r.body) as List<dynamic>;
  }
  Future<List<dynamic>> journal() async {
    final r = await http.get(_uri('/journal/trades'), headers: await _headers()).timeout(const Duration(seconds: 10));
    if (r.statusCode != 200) throw Exception('HTTP ${r.statusCode}');
    return jsonDecode(r.body) as List<dynamic>;
  }
  Future<Map<String,dynamic>> createSignal({
    required String symbol,
    required String direction,
    required double entry,
    required double stopLoss,
    required double target1,
    required Map<String,dynamic> features,
  }) async {
    final r = await http.post(_uri('/signals'),
      headers: await _headers(json:true),
      body: jsonEncode({
        'symbol': symbol,
        'direction': direction,
        'entry': entry,
        'stop_loss': stopLoss,
        'target1': target1,
        'features': features,
      })).timeout(const Duration(seconds: 15));
    if (r.statusCode != 200) throw Exception('Save signal HTTP ${r.statusCode}: ${r.body}');
    return jsonDecode(r.body) as Map<String,dynamic>;
  }
  Future<Map<String,dynamic>> marketCandles(String key) async { final u=_uri('/market/candles/intraday').replace(queryParameters:{'instrument_key':key,'unit':'minutes','interval':'1'}); final r=await http.get(u,headers:await _headers()).timeout(const Duration(seconds:20)); if(r.statusCode!=200) throw Exception('Market candles HTTP ${r.statusCode}: ${r.body}'); return jsonDecode(r.body) as Map<String,dynamic>; }
  Future<Map<String,dynamic>> marketQuote(String key) async { final u=_uri('/market/quotes').replace(queryParameters:{'instrument_keys':key}); final r=await http.get(u,headers:await _headers()).timeout(const Duration(seconds:20)); if(r.statusCode!=200) throw Exception('Market quote HTTP ${r.statusCode}: ${r.body}'); return jsonDecode(r.body) as Map<String,dynamic>; }
  Future<Map<String,dynamic>> trainCsv(PlatformFile file) async { final req=http.MultipartRequest('POST',_uri('/ml/train-csv')); final token=await FirebaseAuth.instance.currentUser?.getIdToken(); final check=await FirebaseAppCheck.instance.getToken(); if(token!=null)req.headers['Authorization']='Bearer $token'; if(check!=null)req.headers['X-Firebase-AppCheck']=check; req.files.add(http.MultipartFile.fromBytes('file',file.bytes!,filename:file.name)); final streamed=await req.send().timeout(const Duration(minutes:10)); final body=await streamed.stream.bytesToString(); if(streamed.statusCode!=200)throw Exception('Training HTTP ${streamed.statusCode}: $body'); return jsonDecode(body) as Map<String,dynamic>; }
  Future<Map<String,dynamic>> predictT1(Map<String,dynamic> features) async {
    final r = await http.post(_uri('/predictions/estimate'), headers: await _headers(json:true), body: jsonEncode({'features':features})).timeout(const Duration(seconds:20));
    if (r.statusCode != 200) throw Exception('Prediction HTTP ${r.statusCode}: ${r.body}');
    return jsonDecode(r.body) as Map<String,dynamic>;
  }
  Future<Map<String,dynamic>> analyze(String symbol, String direction, Map<String,dynamic> features) async {
    final r = await http.post(_uri('/signals/analyze'), headers: await _headers(json:true),
      body: jsonEncode({'symbol':symbol,'direction':direction,'features':features})).timeout(const Duration(seconds: 20));
    if (r.statusCode != 200) throw Exception('Analysis HTTP ${r.statusCode}: ${r.body}');
    return jsonDecode(r.body) as Map<String,dynamic>;
  }
}

class AuthGate extends StatelessWidget { const AuthGate({super.key}); @override Widget build(BuildContext context) => StreamBuilder<User?>(stream: FirebaseAuth.instance.authStateChanges(), builder:(context,snapshot){ if(snapshot.connectionState==ConnectionState.waiting) return const Scaffold(backgroundColor:ink,body:Center(child:CircularProgressIndicator())); if(snapshot.data==null) return const LoginPage(); return const AppShell(); }); }

class FirebaseSetupPage extends StatelessWidget { const FirebaseSetupPage({super.key}); @override Widget build(BuildContext context)=>const Scaffold(backgroundColor:ink,body:Center(child:Padding(padding:EdgeInsets.all(24),child:Text('Firebase is not configured. Build with FIREBASE_API_KEY, FIREBASE_APP_ID, FIREBASE_PROJECT_ID and FIREBASE_MESSAGING_SENDER_ID. Authentication is intentionally not bypassed.',textAlign:TextAlign.center,style:TextStyle(color:Colors.white,fontSize:15))))); }

class LoginPage extends StatefulWidget { const LoginPage({super.key}); @override State<LoginPage> createState()=>_LoginPageState(); }
class _LoginPageState extends State<LoginPage> { final email=TextEditingController(), password=TextEditingController(); bool busy=false, create=false; String? error; @override void dispose(){email.dispose();password.dispose();super.dispose();} Future<void> submit() async { setState(() { busy=true; error=null; }); try { if(create){await FirebaseAuth.instance.createUserWithEmailAndPassword(email:email.text.trim(),password:password.text);} else {await FirebaseAuth.instance.signInWithEmailAndPassword(email:email.text.trim(),password:password.text);} } on FirebaseAuthException catch(e){setState(()=>error=e.message??e.code);} finally {if(mounted)setState(()=>busy=false);} } @override Widget build(BuildContext context)=>Scaffold(backgroundColor:ink,body:Center(child:SingleChildScrollView(padding:const EdgeInsets.all(24),child:ConstrainedBox(constraints:const BoxConstraints(maxWidth:420),child:Column(crossAxisAlignment:CrossAxisAlignment.stretch,children:[const Icon(Icons.query_stats,color:teal,size:58),const SizedBox(height:16),const Text('SIGNAL DOCTOR PRO',textAlign:TextAlign.center,style:TextStyle(fontSize:24,fontWeight:FontWeight.w900)),const Text('V6.0.0  •  SECURE SESSION',textAlign:TextAlign.center,style:TextStyle(color:teal,letterSpacing:2)),const SizedBox(height:30),TextField(controller:email,keyboardType:TextInputType.emailAddress,decoration:const InputDecoration(labelText:'Email')),const SizedBox(height:12),TextField(controller:password,obscureText:true,decoration:const InputDecoration(labelText:'Password')),if(error!=null)Padding(padding:const EdgeInsets.only(top:12),child:Text(error!,style:const TextStyle(color:Colors.redAccent))),const SizedBox(height:18),FilledButton(onPressed:busy?null:submit,child:Text(busy?'PLEASE WAIT':create?'CREATE ACCOUNT':'SIGN IN')),TextButton(onPressed:busy?null:()=>setState(()=>create=!create),child:Text(create?'Already registered? Sign in':'New user? Create account'))]))))); }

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
      DashboardPage(connection:connection,apiVersion:apiVersion,signals:signals,trades:trades,ml:ml,refreshing:refreshing,onRefresh:refreshAll,onOpenSignals:()=>setState(()=>index=1),api:api),
      SignalPage(api:api,onSaved:refreshAll),
      IntelligencePage(ml:ml,onRefresh:refreshAll,api:api),
      JournalPage(trades:trades,onRefresh:refreshAll),
      MarketDataPage(api:api),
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
        NavigationDestination(icon:Icon(Icons.candlestick_chart),selectedIcon:Icon(Icons.candlestick_chart),label:'Market'),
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
  const DashboardPage({super.key,required this.connection,required this.apiVersion,required this.signals,required this.trades,required this.ml,required this.refreshing,required this.onRefresh,required this.onOpenSignals,required this.api});
  final String connection,apiVersion; final List<dynamic> signals,trades; final Map<String,dynamic> ml; final bool refreshing; final VoidCallback onRefresh,onOpenSignals; final ApiService api;
  @override Widget build(BuildContext context)=>PageFrame(kicker:'Signal Doctor Pro  /  V6.0.0',title:'Trading overview',subtitle:'Your market intelligence workspace',trailing:refreshing?const SizedBox(width:20,height:20,child:CircularProgressIndicator(strokeWidth:2)):IconButton(onPressed:onRefresh,icon:const Icon(Icons.refresh,color:teal)),children:[
    Panel(child:Row(children:[Container(width:42,height:42,decoration:BoxDecoration(color:(connection=='Connected'?teal:Colors.orange).withOpacity(.13),borderRadius:BorderRadius.circular(13)),child:Icon(connection=='Connected'?Icons.cloud_done:Icons.cloud_off,color:connection=='Connected'?teal:Colors.orange)),const SizedBox(width:12),Expanded(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text('Backend $connection',style:const TextStyle(fontWeight:FontWeight.w700)),Text('API v$apiVersion  •  ${connection=='Connected'?'Services responding':'Check connection settings'}',style:const TextStyle(color:muted,fontSize:12))])),Container(width:8,height:8,decoration:BoxDecoration(color:connection=='Connected'?teal:Colors.orange,shape:BoxShape.circle))])),
    Row(children:[Expanded(child:StatTile(label:'Saved signals',value:'${signals.length}',icon:Icons.bolt,color:teal)),const SizedBox(width:10),Expanded(child:StatTile(label:'Journal trades',value:'${trades.length}',icon:Icons.receipt_long,color:const Color(0xFF79A9FF)))]),
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Quick actions'),const SizedBox(height:14),Row(children:[Expanded(child:ActionTile(icon:Icons.add_chart,label:'Analyze signal',onTap:onOpenSignals)),const SizedBox(width:10),Expanded(child:ActionTile(icon:Icons.insights,label:'Model status',onTap:()=>Navigator.of(context).push(MaterialPageRoute(builder:(_)=>Scaffold(backgroundColor:ink,body:SafeArea(child:IntelligencePage(ml:ml,onRefresh:onRefresh,api:api))))))])])),
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('V6 modules'),const SizedBox(height:12),Row(children:[Expanded(child:ActionTile(icon:Icons.account_balance_wallet_outlined,label:'Paper Trading',onTap:()=>Navigator.of(context).push(MaterialPageRoute(builder:(_)=>PaperTradingPage(api:api))))),const SizedBox(width:10),Expanded(child:ActionTile(icon:Icons.auto_awesome,label:'ChatGPT AI',onTap:()=>Navigator.of(context).push(MaterialPageRoute(builder:(_)=>ChatGPTAssistantPage(api:api))))])])),
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Intelligence status'),const SizedBox(height:12),StatusLine(label:'Signal validation',value:'Available',good:true),StatusLine(label:'ML probability',value:ml['probabilities_enabled']==true?'Validated model active':'Not enabled',good:ml['probabilities_enabled']==true),StatusLine(label:'Upstox market feed',value:'Configure credentials',good:false),StatusLine(label:'Backtesting',value:'Engine setup required',good:false)])),
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Recent signals',action:Text('${signals.length} total',style:const TextStyle(color:muted,fontSize:12))),const SizedBox(height:10),if(signals.isEmpty)const EmptyState(icon:Icons.inbox_outlined,title:'No saved signals yet',subtitle:'Analyze a setup and save it to start your signal history.') else ...signals.take(4).map((s)=>SignalListRow(item:Map<String,dynamic>.from(s as Map)))])),
    const Text('Risk note: Signal quality scores are not win probabilities. Use position sizing and independent risk controls.',style:TextStyle(color:muted,fontSize:11,height:1.5)),
  ]);
}

class SignalPage extends StatefulWidget { const SignalPage({super.key,required this.api,required this.onSaved}); final ApiService api; final VoidCallback onSaved; @override State<SignalPage> createState()=>_SignalPageState(); }
class _SignalPageState extends State<SignalPage> {
  final symbol=TextEditingController(); final entry=TextEditingController(); final stop=TextEditingController(); final target=TextEditingController();
  String direction='LONG'; bool busy=false; bool saving=false; String? error; String? saveMessage; Map<String,dynamic>? result; Map<String,dynamic>? prediction; Map<String,dynamic> analyzedFeatures = {};
  String? analyzedSymbol;
  String? analyzedDirection;
  @override void dispose(){symbol.dispose();entry.dispose();stop.dispose();target.dispose();super.dispose();}
  Future<void> analyze() async {
    FocusScope.of(context).unfocus();
    final e = double.tryParse(entry.text);
    final s = double.tryParse(stop.text);
    final t = double.tryParse(target.text);

    if (symbol.text.trim().isEmpty || e == null || s == null || t == null ||
        e <= 0 || s <= 0 || t <= 0) {
      setState(() => error = 'Enter a symbol and valid positive Entry, Stop Loss and Target 1 values.');
      return;
    }

    if ((direction == 'LONG' && (s >= e || t <= e)) ||
        (direction == 'SHORT' && (s <= e || t >= e))) {
      setState(() => error = 'Check price levels: LONG requires SL < Entry < Target; SHORT requires Target < Entry < SL.');
      return;
    }

    setState(() {
      busy = true;
      error = null;
      result = null;
      prediction = null;
      saveMessage = null;
    });

    try {
      final risk = (e - s).abs();
      final reward = (t - e).abs();

      final features = <String, dynamic>{
        'price': e,
        'entry': e,
        'stop_loss': s,
        'target1': t,
        'rr_t1': reward / risk,
      };


      final analysisResult = await widget.api.analyze(
        symbol.text.trim().toUpperCase(),
        direction,
        features,
      );

      Map<String, dynamic> predictionResult;
      try {
        predictionResult = await widget.api.predictT1(features);
      } catch (predictionError) {
        predictionResult = {
          'status': 'UNAVAILABLE',
          'message': predictionError.toString(),
        };
      }

      if (mounted) {
        analyzedFeatures = Map<String, dynamic>.from(features);
        analyzedSymbol = symbol.text.trim().toUpperCase();
        analyzedDirection = direction;
        setState(() {
          result = analysisResult;
          prediction = predictionResult;
        });
      }
    } catch (ex) {
      if (mounted) setState(() => error = ex.toString());
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  Future<void> saveSignal() async {
    final e=double.tryParse(entry.text), s=double.tryParse(stop.text), t=double.tryParse(target.text);
    if(e==null||s==null||t==null){setState(()=>saveMessage='Enter valid price levels before saving.');return;}
    if (result == null || analyzedFeatures.isEmpty ||
        analyzedFeatures['entry'] != e ||
        analyzedFeatures['stop_loss'] != s ||
        analyzedFeatures['target1'] != t ||
        analyzedSymbol != symbol.text.trim().toUpperCase() ||
        analyzedDirection != direction) {
      setState(() => saveMessage = 'Run analysis again before saving this setup.');
      return;
    }
    setState(() { saving=true; saveMessage=null; });
    try { final saved=await widget.api.createSignal(symbol:symbol.text.trim().toUpperCase(),direction:direction,entry:e,stopLoss:s,target1:t,features:analyzedFeatures); if(mounted){setState(()=>saveMessage='Saved successfully · ID ${saved['id']}');widget.onSaved();} }
    catch(ex){if(mounted)setState(()=>saveMessage='Save failed: $ex');}
    finally{if(mounted)setState(()=>saving=false);}
  }
  @override Widget build(BuildContext context)=>PageFrame(kicker:'Signal workspace',title:'Analyze a setup',subtitle:'Validate structure, risk and evidence before execution',children:[
    Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Signal details'),const SizedBox(height:14),TextField(controller:symbol,textCapitalization:TextCapitalization.characters,decoration:const InputDecoration(labelText:'Trading symbol',hintText:'e.g. RELIANCE, NIFTY')),const SizedBox(height:12),DropdownButtonFormField<String>(value:direction,decoration:const InputDecoration(labelText:'Trade direction'),items:const [DropdownMenuItem(value:'LONG',child:Text('LONG  ·  Buy setup')),DropdownMenuItem(value:'SHORT',child:Text('SHORT  ·  Sell setup'))],onChanged:(v)=>setState(()=>direction=v??'LONG')),
      const SizedBox(height:12),Row(children:[Expanded(child:PriceField(label:'Entry price',controller:entry)),const SizedBox(width:9),Expanded(child:PriceField(label:'Stop loss',controller:stop))]),const SizedBox(height:12),PriceField(label:'Target 1',controller:target),const SizedBox(height:17),SizedBox(width:double.infinity,height:50,child:FilledButton.icon(onPressed:busy?null:analyze,icon:busy?const SizedBox(width:17,height:17,child:CircularProgressIndicator(strokeWidth:2)):const Icon(Icons.auto_graph),label:Text(busy?'ANALYZING SETUP':'RUN ANALYSIS'))),if(error!=null)Padding(padding:const EdgeInsets.only(top:12),child:Text(error!,style:const TextStyle(color:Color(0xFFFF7777),fontSize:12))),
    ])),
    if(result!=null && prediction!=null)Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('T1 win probability'),const SizedBox(height:8),Text(prediction!['status']=='PREDICTED'?'${((prediction!['t1_probability'] as num)*100).toStringAsFixed(1)}%':'NOT AVAILABLE',style:const TextStyle(fontSize:32,fontWeight:FontWeight.w900,color:teal)),Text(prediction!['status']=='PREDICTED'?'Calibrated model ${prediction!['model_version']}':'${prediction!['status']}: train and validate the model first.',style:const TextStyle(color:muted,fontSize:11))])),
    if(result!=null)Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[AnalysisReport(result:result!),const SizedBox(height:12),SizedBox(width:double.infinity,child:OutlinedButton.icon(onPressed:saving?null:saveSignal,icon:const Icon(Icons.bookmark_add_outlined),label:Text(saving?'SAVING...':'SAVE SIGNAL'))),if(saveMessage!=null)Padding(padding:const EdgeInsets.only(top:8),child:Text(saveMessage!,style:const TextStyle(color:teal,fontSize:11)))])),
    const Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('Analysis coverage'),SizedBox(height:8),Text('The current V5.4.18-derived engine evaluates supplied evidence. For full trend, momentum, volume and VWAP scoring, connect a validated candle/indicator feed. Missing inputs remain missing; they are not guessed.',style:TextStyle(color:muted,height:1.55,fontSize:12))])),
  ]);
}

class AnalysisReport extends StatelessWidget { const AnalysisReport({super.key,required this.result}); final Map<String,dynamic> result; @override Widget build(BuildContext context){final reasons=(result['reasons'] as List?)??[];final score=result['score']??'—';return Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Decision report'),const SizedBox(height:13),Row(children:[Expanded(child:BigMetric(label:'Quality score',value:'$score',suffix:'/100')),const SizedBox(width:10),Expanded(child:BigMetric(label:'Grade',value:'${result['grade']??'—'}')),const SizedBox(width:10),Expanded(child:BigMetric(label:'Decision',value:'${result['action']??'—'}'))]),const Divider(color:line,height:25),Text('Data completeness  ${result['data_quality']??'—'}%',style:const TextStyle(fontWeight:FontWeight.w700)),const SizedBox(height:10),const Text('Key findings',style:TextStyle(color:muted,fontSize:12,fontWeight:FontWeight.w600)),const SizedBox(height:7),if(reasons.isEmpty)const Text('No additional reasons returned.') else ...reasons.map((r)=>Padding(padding:const EdgeInsets.only(bottom:6),child:Row(crossAxisAlignment:CrossAxisAlignment.start,children:[const Icon(Icons.circle,size:6,color:teal),const SizedBox(width:8),Expanded(child:Text('$r',style:const TextStyle(fontSize:12,height:1.4)))]))),const SizedBox(height:8),const Text('This is a heuristic setup-quality assessment, not a win probability or a guaranteed trade outcome.',style:TextStyle(color:Color(0xFFFFC46B),fontSize:11,height:1.4))]);} }

class IntelligencePage extends StatefulWidget { const IntelligencePage({super.key,required this.ml,required this.onRefresh,required this.api}); final Map<String,dynamic> ml; final VoidCallback onRefresh; final ApiService api; @override State<IntelligencePage> createState()=>_IntelligencePageState(); }
class _IntelligencePageState extends State<IntelligencePage> { bool uploading=false; String? trainingMessage; @override Widget build(BuildContext context){ final ml=widget.ml; final onRefresh=widget.onRefresh; final api=widget.api; final enabled=ml['probabilities_enabled']==true;return PageFrame(kicker:'Evidence & model governance',title:'Intelligence center',subtitle:'Model readiness, prediction controls and validation',trailing:IconButton(onPressed:onRefresh,icon:const Icon(Icons.refresh,color:teal)),children:[Panel(child:Row(children:[Icon(enabled?Icons.verified:Icons.model_training,color:enabled?teal:Colors.orange,size:30),const SizedBox(width:12),Expanded(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text(enabled?'Validated model active':'Model not deployed',style:const TextStyle(fontWeight:FontWeight.w700,fontSize:16)),Text('Status: ${ml['status']??'UNKNOWN'}',style:const TextStyle(color:muted,fontSize:12))]))])),Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Prediction availability'),const SizedBox(height:12),_AvailabilityRow(label:'T1 win probability',value:enabled?'Enabled':'Unavailable',active:enabled),_AvailabilityRow(label:'T2 probability',value:enabled?'Check model output':'Unavailable',active:enabled),_AvailabilityRow(label:'Stop-loss risk',value:enabled?'Check model output':'Unavailable',active:enabled),_AvailabilityRow(label:'Calibration',value:ml['calibration_status']??'Not verified',active:ml['calibration_status']=='PASSED')])),const Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('Required before release'),SizedBox(height:10),Bullet('Chronological train / validation / test split'),Bullet('No future-candle or target leakage'),Bullet('Probability calibration and reliability checks'),Bullet('Out-of-sample performance and drift monitoring'),Bullet('Model version, dataset hash and audit record')])),Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Train T1 probability model'),const SizedBox(height:8),const Text('Upload a resolved backtest CSV. Required: signal_time, outcome and at least three numeric pre-signal features.',style:TextStyle(color:muted,fontSize:11,height:1.4)),const SizedBox(height:12),SizedBox(width:double.infinity,child:FilledButton.icon(onPressed:uploading?null:()async{ final picked=await FilePicker.platform.pickFiles(type:FileType.custom,allowedExtensions:['csv'],withData:true); if(picked==null||picked.files.single.bytes==null)return; setState(()=>uploading=true); try { final result=await api.trainCsv(picked.files.single); if(mounted)setState(()=>trainingMessage='${result['status']} • AUC ${result['test_auc']??'—'} • Brier ${result['test_brier_score']??'—'}'); onRefresh(); } catch(e){if(mounted)setState(()=>trainingMessage='Training failed: $e');} finally{if(mounted)setState(()=>uploading=false);} },icon:const Icon(Icons.upload_file),label:Text(uploading?'TRAINING MODEL...':'UPLOAD BACKTEST CSV & TRAIN'))),if(trainingMessage!=null)Padding(padding:const EdgeInsets.only(top:10),child:Text(trainingMessage!,style:const TextStyle(color:teal,fontSize:11)))])),const Text('A heuristic score must never be displayed as a T1 probability. The prediction endpoint remains disabled until a validated model is registered.',style:TextStyle(color:muted,fontSize:11,height:1.5))]);} }

class MarketDataPage extends StatefulWidget { const MarketDataPage({super.key,required this.api}); final ApiService api; @override State<MarketDataPage> createState()=>_MarketDataPageState(); }
class _MarketDataPageState extends State<MarketDataPage>{ final keyController=TextEditingController(text:'NSE_EQ|INE002A01018'); bool busy=false; String? error; Map<String,dynamic>? candles,quote; Future<void> load() async { FocusScope.of(context).unfocus(); setState(() { busy=true; error=null; }); try { final c=await widget.api.marketCandles(keyController.text.trim()); final q=await widget.api.marketQuote(keyController.text.trim()); if(mounted)setState(() { candles=c; quote=q; }); } catch(e){if(mounted)setState(()=>error=e.toString());} finally{if(mounted)setState(()=>busy=false);} } @override void dispose(){keyController.dispose();super.dispose();} @override Widget build(BuildContext context)=>PageFrame(kicker:'Upstox V3 market feed',title:'Live market data',subtitle:'Refresh current quote and 1-minute intraday candles',children:[Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Instrument lookup'),const SizedBox(height:10),TextField(controller:keyController,decoration:const InputDecoration(labelText:'Upstox instrument key',hintText:'NSE_EQ|INE002A01018')),const SizedBox(height:12),SizedBox(width:double.infinity,child:FilledButton.icon(onPressed:busy?null:load,icon:busy?const SizedBox(width:16,height:16,child:CircularProgressIndicator(strokeWidth:2)):const Icon(Icons.sync),label:Text(busy?'FETCHING...':'FETCH QUOTE + 1-MIN CANDLES'))),if(error!=null)Padding(padding:const EdgeInsets.only(top:10),child:Text(error!,style:const TextStyle(color:Colors.redAccent,fontSize:11)))])),if(quote!=null)Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Market quote response'),const SizedBox(height:8),Text(const JsonEncoder.withIndent('  ').convert(quote),style:const TextStyle(color:teal,fontSize:10))])),if(candles!=null)Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('1-minute candles • ${candles!['count']} received'),const SizedBox(height:8),...(candles!['candles'] as List).take(20).map((c)=>Padding(padding:const EdgeInsets.symmetric(vertical:5),child:Text('${c['timestamp']}  O ${c['open']}  H ${c['high']}  L ${c['low']}  C ${c['close']}  V ${c['volume']}',style:const TextStyle(color:muted,fontSize:10))))])),const Text('Data access requires a valid Upstox access token configured on the backend. This page uses REST refresh; it is not a continuous WebSocket streaming chart.',style:TextStyle(color:muted,fontSize:11,height:1.5))]);}}

class JournalPage extends StatelessWidget { const JournalPage({super.key,required this.trades,required this.onRefresh}); final List<dynamic> trades; final VoidCallback onRefresh; @override Widget build(BuildContext context)=>PageFrame(kicker:'Execution records',title:'Trade journal',subtitle:'Review recorded outcomes and execution history',trailing:IconButton(onPressed:onRefresh,icon:const Icon(Icons.refresh,color:teal)),children:[Panel(child:Row(children:[Expanded(child:BigMetric(label:'Recorded trades',value:'${trades.length}')),const SizedBox(width:12),Expanded(child:BigMetric(label:'Open positions',value:'${trades.where((x)=>(x as Map)['outcome']=='OPEN').length}'))])),if(trades.isEmpty)const Panel(child:EmptyState(icon:Icons.menu_book_outlined,title:'Your journal is empty',subtitle:'Trade records will appear here when they are added through the journal API.')) else ...trades.map((x)=>Panel(child:JournalRow(item:Map<String,dynamic>.from(x as Map))))]);} }

class SettingsPage extends StatefulWidget { const SettingsPage({super.key,required this.url,required this.status,required this.error,required this.onSave}); final String url,status; final String? error; final Future<void> Function(String) onSave; @override State<SettingsPage> createState()=>_SettingsPageState(); }
class _SettingsPageState extends State<SettingsPage>{late final TextEditingController url; bool saving=false; @override void initState(){super.initState();url=TextEditingController(text:widget.url);}@override void dispose(){url.dispose();super.dispose();} @override Widget build(BuildContext context)=>PageFrame(kicker:'Application configuration',title:'Settings',subtitle:'Backend endpoint and service connectivity',children:[Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Backend connection'),const SizedBox(height:12),TextField(controller:url,keyboardType:TextInputType.url,decoration:const InputDecoration(labelText:'API base URL',hintText:'http://127.0.0.1:8000/api/v1')),const SizedBox(height:10),Text('Current status: ${widget.status}',style:TextStyle(color:widget.status=='Connected'?teal:Colors.orange,fontWeight:FontWeight.w700)),if(widget.error!=null)Padding(padding:const EdgeInsets.only(top:8),child:Text(widget.error!,style:const TextStyle(color:Color(0xFFFF7777),fontSize:11))),const SizedBox(height:13),SizedBox(width:double.infinity,child:FilledButton(onPressed:saving?null:()async{setState(()=>saving=true);await widget.onSave(url.text.trim());if(mounted)setState(()=>saving=false);},child:Text(saving?'CHECKING...':'SAVE & TEST CONNECTION')))])),const Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('Service configuration'),SizedBox(height:10),StatusLine(label:'Upstox market data',value:'Not configured',good:false),StatusLine(label:'Firebase authentication',value:'Not configured',good:false),StatusLine(label:'Cloud sync',value:'Not configured',good:false),StatusLine(label:'Play Billing / premium',value:'Not configured',good:false)])),Panel(child:ListTile(contentPadding:EdgeInsets.zero,leading:Icon(Icons.logout,color:Colors.orange),title:Text('Sign out'),subtitle:Text(FirebaseAuth.instance.currentUser?.email??''),onTap:()=>FirebaseAuth.instance.signOut())),const Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[SectionTitle('Build information'),SizedBox(height:8),Text('Signal Doctor Pro 6.0.0 • Flutter Android client • API v1',style:TextStyle(color:muted,fontSize:12)),SizedBox(height:7),Text('Never place Upstox access tokens, Firebase service credentials or private keys in screenshots or a public Git repository.',style:TextStyle(color:Color(0xFFFFC46B),fontSize:11,height:1.5))]))]);}}

class StatTile extends StatelessWidget{const StatTile({super.key,required this.label,required this.value,required this.icon,required this.color});final String label,value;final IconData icon;final Color color;@override Widget build(BuildContext context)=>Container(padding:const EdgeInsets.all(15),decoration:BoxDecoration(color:panel,borderRadius:BorderRadius.circular(18),border:Border.all(color:line.withOpacity(.6))),child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Icon(icon,color:color,size:20),const SizedBox(height:13),Text(value,style:const TextStyle(fontSize:25,fontWeight:FontWeight.w800)),Text(label,style:const TextStyle(color:muted,fontSize:11))]));}}
class ActionTile extends StatelessWidget{const ActionTile({super.key,required this.icon,required this.label,required this.onTap});final IconData icon;final String label;final VoidCallback onTap;@override Widget build(BuildContext context)=>InkWell(onTap:onTap,borderRadius:BorderRadius.circular(14),child:Container(padding:const EdgeInsets.all(13),decoration:BoxDecoration(color:panel2,borderRadius:BorderRadius.circular(14)),child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Icon(icon,color:teal),const SizedBox(height:9),Text(label,style:const TextStyle(fontWeight:FontWeight.w600,fontSize:12))])));}}
class StatusLine extends StatelessWidget{const StatusLine({super.key,required this.label,required this.value,required this.good});final String label,value;final bool good;@override Widget build(BuildContext context)=>Padding(padding:const EdgeInsets.symmetric(vertical:6),child:Row(children:[Icon(good?Icons.check_circle:Icons.pending_outlined,color:good?teal:Colors.orange,size:16),const SizedBox(width:9),Expanded(child:Text(label,style:const TextStyle(fontSize:12))),Text(value,style:const TextStyle(color:muted,fontSize:11))]));}}
class _AvailabilityRow extends StatelessWidget{const _AvailabilityRow({required this.label,required this.value,required this.active});final String label,value;final bool active;@override Widget build(BuildContext context)=>StatusLine(label:label,value:value,good:active);}
class Bullet extends StatelessWidget{const Bullet(this.text,{super.key});final String text;@override Widget build(BuildContext context)=>Padding(padding:const EdgeInsets.symmetric(vertical:5),child:Row(crossAxisAlignment:CrossAxisAlignment.start,children:[const Icon(Icons.check,color:teal,size:16),const SizedBox(width:9),Expanded(child:Text(text,style:const TextStyle(fontSize:12,color:muted)))]));}
class PriceField extends StatelessWidget{const PriceField({super.key,required this.label,required this.controller});final String label;final TextEditingController controller;@override Widget build(BuildContext context)=>TextField(controller:controller,keyboardType:const TextInputType.numberWithOptions(decimal:true),decoration:InputDecoration(labelText:label));}
class BigMetric extends StatelessWidget{const BigMetric({super.key,required this.label,required this.value,this.suffix=''});final String label,value,suffix;@override Widget build(BuildContext context)=>Container(padding:const EdgeInsets.all(12),decoration:BoxDecoration(color:panel2,borderRadius:BorderRadius.circular(13)),child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text(label,style:const TextStyle(color:muted,fontSize:10)),const SizedBox(height:5),Text('$value$suffix',maxLines:1,overflow:TextOverflow.ellipsis,style:const TextStyle(fontSize:19,fontWeight:FontWeight.w800))]));}}
class EmptyState extends StatelessWidget{const EmptyState({super.key,required this.icon,required this.title,required this.subtitle});final IconData icon;final String title,subtitle;@override Widget build(BuildContext context)=>Center(child:Padding(padding:const EdgeInsets.symmetric(vertical:20),child:Column(children:[Icon(icon,color:muted,size:30),const SizedBox(height:8),Text(title,style:const TextStyle(fontWeight:FontWeight.w700)),const SizedBox(height:4),Text(subtitle,textAlign:TextAlign.center,style:const TextStyle(color:muted,fontSize:11,height:1.4))])));}}
class SignalListRow extends StatelessWidget{const SignalListRow({super.key,required this.item});final Map<String,dynamic> item;@override Widget build(BuildContext context)=>Padding(padding:const EdgeInsets.symmetric(vertical:7),child:Row(children:[Container(width:34,height:34,decoration:BoxDecoration(color:teal.withOpacity(.12),borderRadius:BorderRadius.circular(10)),child:Icon(item['direction']=='SHORT'?Icons.south_west:Icons.north_east,color:teal,size:18)),const SizedBox(width:10),Expanded(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text('${item['symbol']??'—'}  ·  ${item['direction']??'—'}',style:const TextStyle(fontWeight:FontWeight.w700,fontSize:12)),Text('Entry ${item['entry']??'—'}  /  SL ${item['stop_loss']??'—'}',style:const TextStyle(color:muted,fontSize:10))])),Text('${item['status']??'NEW'}',style:const TextStyle(color:teal,fontSize:10,fontWeight:FontWeight.w700))]));}}
class JournalRow extends StatelessWidget{const JournalRow({super.key,required this.item});final Map<String,dynamic> item;@override Widget build(BuildContext context)=>Row(children:[const Icon(Icons.receipt_long,color:teal),const SizedBox(width:10),Expanded(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[Text('${item['outcome']??'OPEN'}',style:const TextStyle(fontWeight:FontWeight.w700)),Text('Entry ${item['entry_price']??'—'}  •  Exit ${item['exit_price']??'—'}',style:const TextStyle(color:muted,fontSize:11))])),Text('${item['realized_r']??'—'} R',style:const TextStyle(fontWeight:FontWeight.w700))]));}}


class PaperTradingPage extends StatefulWidget {
  const PaperTradingPage({super.key,required this.api}); final ApiService api;
  @override State<PaperTradingPage> createState()=>_PaperTradingPageState();
}
class _PaperTradingPageState extends State<PaperTradingPage> {
  Map<String,dynamic>? wallet; List<dynamic> positions=[]; bool busy=false; String? message;
  final symbol=TextEditingController(text:'RELIANCE'), qty=TextEditingController(text:'1'), price=TextEditingController(); String direction='LONG';
  @override void initState(){super.initState();refresh();}
  @override void dispose(){symbol.dispose();qty.dispose();price.dispose();super.dispose();}
  Future<void> refresh() async {setState(()=>busy=true);try{final w=await widget.api.paperWallet();final p=await widget.api.paperPositions();if(mounted)setState(() { wallet=w; positions=p; });}catch(e){if(mounted)setState(()=>message=e.toString());}finally{if(mounted)setState(()=>busy=false);}}
  Future<void> place() async {final q=int.tryParse(qty.text),p=double.tryParse(price.text);if(q==null||p==null||q<=0||p<=0){setState(()=>message='Enter a valid quantity and reference price.');return;}setState(()=>busy=true);try{final r=await widget.api.paperOrder(symbol:symbol.text.trim(),direction:direction,quantity:q,price:p);if(mounted)setState(()=>message='Paper order filled at ${r['fill_price']} • fee ₹${r['fee']}');await refresh();}catch(e){if(mounted)setState(()=>message=e.toString());}finally{if(mounted)setState(()=>busy=false);}}
  @override Widget build(BuildContext context)=>Scaffold(backgroundColor:ink,appBar:AppBar(backgroundColor:ink,title:const Text('Paper Trading')),body:PageFrame(kicker:'SIMULATION ONLY • NO BROKER ORDERS',title:'Virtual portfolio',subtitle:'Reference prices are manually supplied until a trusted quote feed is connected.',children:[if(wallet!=null)Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Virtual wallet • INR'),const SizedBox(height:12),Row(children:[Expanded(child:BigMetric(label:'Equity',value:'₹${wallet!['equity']}')),Expanded(child:BigMetric(label:'Available',value:'₹${wallet!['available_balance']}'))]),Row(children:[Expanded(child:BigMetric(label:'Used margin',value:'₹${wallet!['used_margin']}')),Expanded(child:BigMetric(label:'Unrealized P&L',value:'₹${wallet!['unrealized_pnl']}'))])])),Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Place simulated market order'),const SizedBox(height:10),TextField(controller:symbol,decoration:const InputDecoration(labelText:'Symbol')),const SizedBox(height:9),DropdownButtonFormField<String>(value:direction,decoration:const InputDecoration(labelText:'Direction'),items:const [DropdownMenuItem(value:'LONG',child:Text('LONG')),DropdownMenuItem(value:'SHORT',child:Text('SHORT'))],onChanged:(v)=>setState(()=>direction=v??'LONG')),const SizedBox(height:9),Row(children:[Expanded(child:TextField(controller:qty,keyboardType:TextInputType.number,decoration:const InputDecoration(labelText:'Quantity'))),const SizedBox(width:10),Expanded(child:TextField(controller:price,keyboardType:const TextInputType.numberWithOptions(decimal:true),decoration:const InputDecoration(labelText:'Reference price ₹')))]),const SizedBox(height:12),SizedBox(width:double.infinity,child:FilledButton(onPressed:busy?null:place,child:Text(busy?'PROCESSING...':'PLACE PAPER ORDER'))),const SizedBox(height:8),SizedBox(width:double.infinity,child:OutlinedButton(onPressed:busy?null:()async{final px=double.tryParse(price.text);if(px==null||px<=0){setState(()=>message='Enter a valid mark price.');return;}try{await widget.api.paperMark(symbol.text.trim(),px);await refresh();}catch(e){setState(()=>message=e.toString());}},child:const Text('UPDATE MARK PRICE FOR SYMBOL'))),if(message!=null)Padding(padding:const EdgeInsets.only(top:10),child:Text(message!,style:const TextStyle(color:teal,fontSize:11)))])),Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Open positions'),const SizedBox(height:10),if(positions.isEmpty)const Text('No open paper positions.',style:TextStyle(color:muted)) else ...positions.map((x){final p=Map<String,dynamic>.from(x as Map);return ListTile(contentPadding:EdgeInsets.zero,title:Text('${p['symbol']} • ${p['direction']} × ${p['quantity']}'),subtitle:Text('Entry ₹${p['average_entry']} • LTP reference ₹${p['last_price']}'),trailing:Text('₹${p['unrealized_pnl']}',style:TextStyle(color:(p['unrealized_pnl'] as num)>=0?teal:Colors.orange)),onTap:()=>_close(p)})])),const Text('Execution model: market orders only in this initial integration; 2 bps assumed slippage and 0.03% estimated fee. Supplied reference prices are not independently verified. No real money or broker order is involved.',style:TextStyle(color:muted,fontSize:11,height:1.5))]));
  Future<void> _close(Map<String,dynamic> p) async {final px=double.tryParse(price.text);if(px==null||px<=0){setState(()=>message='Enter an exit reference price in the order form above, then tap the position again.');return;}try{final r=await widget.api.paperClose('${p['id']}',px);setState(()=>message='Closed • net P&L ₹${r['net_pnl']}');await refresh();}catch(e){setState(()=>message=e.toString());}}
}

class ChatGPTAssistantPage extends StatefulWidget {const ChatGPTAssistantPage({super.key,required this.api});final ApiService api;@override State<ChatGPTAssistantPage> createState()=>_ChatGPTAssistantPageState();}
class _ChatGPTAssistantPageState extends State<ChatGPTAssistantPage>{final question=TextEditingController();bool busy=false;String? answer,error;@override void dispose(){question.dispose();super.dispose();}Future<void> ask()async{if(question.text.trim().length<3)return;setState(() { busy=true; error=null; answer=null; });try{final r=await widget.api.askChatGPT(question.text.trim());if(mounted)setState(()=>answer='${r['answer']}\n\n${r['disclaimer']}');}catch(e){if(mounted)setState(()=>error=e.toString());}finally{if(mounted)setState(()=>busy=false);}}@override Widget build(BuildContext context)=>Scaffold(backgroundColor:ink,appBar:AppBar(backgroundColor:ink,title:const Text('ChatGPT AI Assistant')),body:PageFrame(kicker:'SERVER-SIDE OPENAI INTEGRATION',title:'Ask the AI assistant',subtitle:'Explains app metrics and trading-system evidence; cannot execute trades or override the engines.',children:[Panel(child:Column(crossAxisAlignment:CrossAxisAlignment.start,children:[const SectionTitle('Your question'),const SizedBox(height:10),TextField(controller:question,minLines:3,maxLines:6,decoration:const InputDecoration(hintText:'Explain my paper-trading performance or ML validation results...')),const SizedBox(height:12),SizedBox(width:double.infinity,child:FilledButton(onPressed:busy?null:ask,child:Text(busy?'THINKING...':'ASK CHATGPT'))),if(error!=null)Padding(padding:const EdgeInsets.only(top:10),child:Text(error!,style:const TextStyle(color:Colors.orange,fontSize:11)))])),if(answer!=null)Panel(child:SelectableText(answer!,style:const TextStyle(color:Colors.white,height:1.5))),const Text('Requires OPENAI_API_KEY configured on the backend. The key must never be embedded in the Android app. AI explanations do not replace deterministic signal validation or approved ML probabilities.',style:TextStyle(color:muted,fontSize:11,height:1.5))]));}}
