import 'package:flutter_test/flutter_test.dart';
import 'package:signal_doctor_pro/main.dart';

void main() {
  testWidgets('V6.0.0 redesigned app boots', (tester) async {
    await tester.pumpWidget(const SignalDoctorApp());
    expect(find.textContaining('SIGNAL DOCTOR PRO'), findsOneWidget);
    expect(find.text('Trading overview'), findsOneWidget);
    expect(find.text('Overview'), findsOneWidget);
  });
}
