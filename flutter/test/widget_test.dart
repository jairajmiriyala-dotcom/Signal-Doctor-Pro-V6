import 'package:flutter_test/flutter_test.dart';
import 'package:signal_doctor_pro/main.dart';

void main() {
  testWidgets('V6.0.0 blocks access until Firebase client config exists', (tester) async {
    await tester.pumpWidget(const SignalDoctorApp(firebaseReady: false));
    expect(find.textContaining('Firebase is not configured'), findsOneWidget);
  });
}
