// ResQNet - user profile and emergency contact.
//
// Saved on this phone (works with no internet). When the internet copy is
// configured, it is also sent to the Rescue Centre cloud (users collection)
// so the operators can see who sent an SOS. Never required to send an SOS.

import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../services/cloud_sync.dart';

class UserProfile {
  final String name;
  final String phone;
  final String emergencyContact;
  const UserProfile(
      {this.name = '', this.phone = '', this.emergencyContact = ''});

  static const _key = 'resqnet_profile_v1';

  /// Last loaded profile (empty until load() ran).
  static UserProfile current = const UserProfile();

  bool get isEmpty => name.isEmpty && phone.isEmpty && emergencyContact.isEmpty;

  static Future<UserProfile> load() async {
    try {
      final raw = (await SharedPreferences.getInstance()).getString(_key);
      if (raw != null) {
        final j = jsonDecode(raw) as Map<String, dynamic>;
        current = UserProfile(
          name: j['name'] as String? ?? '',
          phone: j['phone'] as String? ?? '',
          emergencyContact: j['emergencyContact'] as String? ?? '',
        );
      }
    } catch (e) {
      debugPrint('Profile could not be read: $e');
    }
    return current;
  }

  Future<void> save() async {
    current = this;
    await (await SharedPreferences.getInstance()).setString(
        _key,
        jsonEncode(
            {'name': name, 'phone': phone, 'emergencyContact': emergencyContact}));
    await CloudSync.instance
        .saveProfile(name: name, phone: phone, contact: emergencyContact);
  }
}

class ProfileScreen extends StatefulWidget {
  const ProfileScreen({super.key});

  @override
  State<ProfileScreen> createState() => _ProfileScreenState();
}

class _ProfileScreenState extends State<ProfileScreen> {
  final _form = GlobalKey<FormState>();
  late final TextEditingController name, phone, contact;
  bool saving = false;

  @override
  void initState() {
    super.initState();
    final p = UserProfile.current;
    name = TextEditingController(text: p.name);
    phone = TextEditingController(text: p.phone);
    contact = TextEditingController(text: p.emergencyContact);
  }

  @override
  void dispose() {
    name.dispose();
    phone.dispose();
    contact.dispose();
    super.dispose();
  }

  String? _phoneCheck(String? v) {
    final t = (v ?? '').trim();
    if (t.isEmpty) return null;
    return RegExp(r'^\+?[0-9 ()-]{6,20}$').hasMatch(t)
        ? null
        : 'Digits, spaces, + ( ) - only';
  }

  Future<void> _save() async {
    if (!_form.currentState!.validate()) return;
    setState(() => saving = true);
    try {
      await UserProfile(
        name: name.text.trim(),
        phone: phone.text.trim(),
        emergencyContact: contact.text.trim(),
      ).save();
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('Profile saved on this phone.')));
      Navigator.of(context).pop();
    } catch (e) {
      if (!mounted) return;
      ScaffoldMessenger.of(context)
          .showSnackBar(SnackBar(content: Text('Not saved: $e')));
    } finally {
      if (mounted) setState(() => saving = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('My profile')),
      body: Form(
        key: _form,
        child: ListView(
          padding: const EdgeInsets.all(20),
          children: [
            const Text(
              'Optional. Helps the Rescue Centre know who needs help. '
              'Sending an SOS never requires it.',
            ),
            const SizedBox(height: 16),
            TextFormField(
              key: const Key('profileName'),
              controller: name,
              maxLength: 60,
              decoration: const InputDecoration(labelText: 'Name'),
            ),
            TextFormField(
              key: const Key('profilePhone'),
              controller: phone,
              maxLength: 20,
              keyboardType: TextInputType.phone,
              validator: _phoneCheck,
              decoration: const InputDecoration(labelText: 'My phone number'),
            ),
            TextFormField(
              key: const Key('profileContact'),
              controller: contact,
              maxLength: 60,
              decoration: const InputDecoration(
                labelText: 'Emergency contact (name and number)',
              ),
            ),
            const SizedBox(height: 12),
            ValueListenableBuilder<CloudStatus>(
              valueListenable: CloudSync.instance.status,
              builder: (_, s, _) => Text(s.text,
                  style: const TextStyle(color: Colors.black54)),
            ),
            const SizedBox(height: 20),
            FilledButton(
              key: const Key('profileSave'),
              onPressed: saving ? null : _save,
              child: saving
                  ? const SizedBox(
                      height: 20,
                      width: 20,
                      child: CircularProgressIndicator(strokeWidth: 2))
                  : const Text('Save'),
            ),
          ],
        ),
      ),
    );
  }
}
